"""The preset create path.

The ordered pre-write gates, the locked name claim (store write THEN register),
the create door, and the declared-seed appliers.
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from typing import Any, overload

from tai42_contract.errors import CallerFacingError, OperationError
from tai42_contract.manifest import ExtensionElement
from tai42_contract.media_formats import ConversionLine
from tai42_contract.presets import (
    PresetBody,
    PresetInputMap,
    PresetOutputMap,
    PresetOwnership,
    PresetSeed,
    PresetSpec,
)
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import TemplatedText
from tai42_kit.db import component_store_configured

from tai42_skeleton.app import instance
from tai42_skeleton.app.bus import FleetResult
from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.db.lock_keys import PRESET_LOCK_NAMESPACE
from tai42_skeleton.operations import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    operation,
)
from tai42_skeleton.operations.errors import OperationFailedError
from tai42_skeleton.operations.ownership_acts import OWNER_ACT_ERRORS
from tai42_skeleton.operations.presets import fanout
from tai42_skeleton.operations.presets.authoring import (
    _assert_body_accepted,
    _body_save_at_door,
    sent_preset_body,
)
from tai42_skeleton.operations.presets.delete import clear_overlay_rows
from tai42_skeleton.operations.presets.displace import displace_record
from tai42_skeleton.operations.presets.models import PresetCreate
from tai42_skeleton.operations.presets.ownership import (
    requested_preset_ownership,
    seeded_preset_ownership,
)
from tai42_skeleton.operations.presets.reach import presets_read_in_reach
from tai42_skeleton.operations.presets.taken_name import (
    LOST_NAME_ERRORS,
    lost_name_refusal,
    refuse_bound_name,
    refuse_taken_name,
)
from tai42_skeleton.operations.presets.views import _create_response
from tai42_skeleton.operations.reference_check import assert_references_resolve
from tai42_skeleton.operations.reference_graph import (
    RegistryReference,
    _composed_origins,
    body_head_references,
)
from tai42_skeleton.operations.response_models.presets import PresetCreateResult
from tai42_skeleton.operations.versioning_gate import require_versioned_store
from tai42_skeleton.presets.manager import preset_name_refusal
from tai42_skeleton.presets.store import stored_preset_ownership
from tai42_skeleton.tools.binding.branch import branch_names
from tai42_skeleton.tools.naming import name_taken_refusal

logger = logging.getLogger(__name__)

# This submodule's own package generation, captured at import time (a reload builds a
# fresh package + submodules together, so each generation's submodule reads its OWN
# package). ``advisory_names_lock`` is read through it at
# call time, so a test's ``monkeypatch.setattr`` on the package attribute is honored.
_pkg = sys.modules["tai42_skeleton.operations.presets"]


@dataclass(frozen=True)
class CreateCrossReferences:
    """A created preset's ``uses`` / ``used_by``, read before its commit."""

    uses: list[str]
    used_by: list[str]


@dataclass(frozen=True)
class _SeedDisplay:
    """A seed's display fields as its preset's overlay row stores them."""

    display_name: str | None
    folder_id: str | None
    tags: list[str]


class PresetSeedRefusedError(RuntimeError, CallerFacingError):
    """A declared preset seed the create path refuses: startup and reload stop on it."""


class _SeedStoredError(Exception):
    """The record a seed's create would write is stored: a sibling process wrote it first."""


async def checked_create_body(
    name: str, fields: dict[str, Any], *, seeded: bool = False, enforce_tier: bool = True
) -> tuple[PresetBody, list[RegistryReference]]:
    """The body a create of ``name`` stores of ``fields``, and the references it composes, once checked.

    The one check of the create and of its dry run, so neither lets through what the other refuses; it
    writes nothing and leaves the document's own rules to the save region. In order: the name's law, the
    reading of the fields sent (a mask among them is refused: nothing stored stands under a new name), the
    body model, the taken name (a ``seeded`` one is refused only where a bound tool holds it), the base,
    the schema ids, the live registry's rules (:func:`_assert_body_accepted`). A base is neither a preset
    nor derived from one: such a base exists only once that preset is bound, so chaining would make
    rehydration order-dependent.
    """
    name_refusal = preset_name_refusal(name)
    if name_refusal is not None:
        raise BadRequestError(name_refusal)
    # Nothing is stored under a name being created, so a mask sent here stands for no value.
    body = sent_preset_body(fields, stored_fixed_kwargs={})
    if seeded:
        refuse_bound_name(name)
    else:
        await refuse_taken_name(name, body.extensions)
    base_refusal = instance.app.preset_manager.base_refusal(body.base_tool)
    if base_refusal is not None:
        raise BadRequestError(base_refusal)
    await assert_references_resolve(body_head_references(body))
    return body, await _assert_body_accepted(body, name=name, enforce_tier=enforce_tier)


async def _stored_record_ownership(name: str) -> PresetOwnership | None:
    """The ownership record of the preset stored under ``name``, or ``None`` where none is."""
    try:
        return await instance.app.presets.store.preset_ownership(name)
    except PresetNotFoundError:
        return None


async def _cross_references(name: str, own: set[str]) -> CreateCrossReferences:
    """``uses`` / ``used_by`` of a preset about to be created, over the presets in the creator's reach read now.

    ``own`` is the tools the new body composes. A body in the creator's reach the walk cannot
    read raises here, before anything is written.
    """
    reached = await presets_read_in_reach()
    origins = {instance.app.tools.base_of(composed) for composed in own}
    used_by: list[str] = []
    for other, preset in reached.items():
        if other != name and name in await _composed_origins(other, preset.body):
            used_by.append(other)
    return CreateCrossReferences(uses=sorted((origins & set(reached)) - {name}), used_by=sorted(used_by))


async def _claim_preset_name(
    name: str, body: PresetBody, tags: list[str] | None, seed: PresetSeed | None
) -> tuple[Any, dict[str, int] | None]:
    """Claim ``name`` and its branch names for a new preset under their fleet-wide advisory locks.

    The store-side existence check, the move of another record off a seed's name, the store write
    with the clean slate under ``name`` and the branch names, and the local register (rolled fully
    back on a register failure) are ONE step no other process can interleave with. The lock is taken
    over every one of those names in one statement, so two creates that would hold one name exclude
    each other whichever worker runs them. Returns the store record plus the fan-out census pinned
    before the first write, which the caller publishes with the lock already released. A stored
    record refuses a request's create; under a ``seed``'s name the record that seed wrote raises
    :class:`_SeedStoredError` and any other is moved to its displaced key.

    The create path acquires that lock here and nowhere else, and nothing under it creates
    a preset, so a create takes it exactly once: the lock runs on a connection of its own,
    so a nested acquire would wait on a lock its own caller holds.
    """
    branches = sorted(branch_names(name, body.extensions))
    # The advisory lock is read through the package object so a monkeypatch bites.
    async with _pkg.advisory_names_lock(SKELETON_COMPONENT, PRESET_LOCK_NAMESPACE, [name, *branches]):
        # The name's existence is re-read from the STORE here: the pre-checks above read
        # THIS worker's registry, which a sibling process's create never reaches. An
        # existing preset conflicts before the clean slate below, so a create of
        # a name already taken never touches that preset's tool_meta overlay.
        stored = await _stored_record_ownership(name)
        if stored is not None and seed is None:
            raise ConflictError(name_taken_refusal(name, f"preset {name}"))
        if stored is not None and stored.seeded_as == name:
            raise _SeedStoredError(name)
        # The names are re-read from the one list under the lock, the own name among them: the
        # store's record check does not see a name that is a stored preset's branch. A holder found
        # here took a name since the pre-check, and its row is its own. A seed asks the bound names
        # alone (its pre-check), its own name's record being displaced, not refused.
        if seed is None:
            await refuse_taken_name(name, body.extensions)
        display = None if seed is None else await _seed_display(seed)

        # Pin the fleet BEFORE the first write below: the move, the store write and
        # the register are all this door's local apply, and the fan-out censuses only
        # when it publishes, on the far side of every one of them.
        census = await fanout._census_at_start(fanout._RELOAD_OP)
        if stored is not None:
            await displace_record(name)

        record = await _store_new_preset(name, branches, body, tags, seed, display)
        try:
            await instance.app.preset_manager.register(
                name,
                body.base_tool,
                body.fixed_kwargs,
                body.extensions,
                body.description,
                body.output_schema,
                body.input_schema,
                input_map=body.input_map,
                output_map=body.output_map,
                state_binding=body.state_binding,
                conversions=body.conversions,
                version=record.active_version,
                record_id=record.id,
            )
        except Exception as register_exc:
            try:
                async with instance.app.versioning.store.transaction() as tx:
                    await instance.app.versioning.store.delete("preset", name, tx=tx)
                    await instance.app.tool_meta.store.delete_meta(name, tx=tx)
            except Exception as delete_exc:
                logger.exception("failed to roll back store row for preset %r after a register failure", name)
                raise delete_exc from register_exc
            # A typed clobber error (the name, or a branch's, was taken by another tool in
            # the window between the pre-checks and the register) maps to 409; any other
            # register failure re-raises loudly.
            if isinstance(register_exc, LOST_NAME_ERRORS):
                raise lost_name_refusal(register_exc) from register_exc
            raise
    return record, census


async def _store_new_preset(
    name: str,
    branches: list[str],
    body: PresetBody,
    tags: list[str] | None,
    seed: PresetSeed | None,
    display: _SeedDisplay | None,
) -> Any:
    """Write the new preset's record and its clean slate in one transaction, and return the record.

    The clean slate covers ``name`` and its ``branches``: a row under any of those names is one a
    tool that once held it left, every holder having been refused under the lock, and the preset
    never inherits it. A seed's ``display`` fields are written with its record, so a start that
    stops part-way leaves both or neither.
    """
    spec = PresetSpec(name=name, description=body.description, base_tool=body.base_tool, fixed_kwargs=body.fixed_kwargs)
    ownership_scope = requested_preset_ownership() if seed is None else seeded_preset_ownership(seed.name)
    try:
        async with ownership_scope as ownership, instance.app.versioning.store.transaction() as tx:
            await clear_overlay_rows([name, *branches], tx)
            record = await instance.app.presets.store.create_preset(
                spec,
                extensions=body.extensions,
                output_schema=body.output_schema,
                input_schema=body.input_schema,
                input_map=body.input_map,
                output_map=body.output_map,
                state_binding=body.state_binding,
                conversions=body.conversions,
                tags=tags,
                ownership=ownership,
                tx=tx,
            )
            if display is not None:
                await instance.app.tool_meta.store.upsert_meta(
                    name,
                    display_name=display.display_name,
                    folder_id=display.folder_id,
                    tags=display.tags,
                    hidden=None,
                    tx=tx,
                )
    except LOST_NAME_ERRORS as exc:
        raise lost_name_refusal(exc) from exc
    return record


@overload
async def _create_preset_core(
    name: str,
    base_tool: str,
    description: str,
    fixed_kwargs: dict[str, Any],
    extensions: list[list[ExtensionElement]],
    output_schema: TemplatedText | dict[str, Any] | None,
    input_schema: TemplatedText | dict[str, Any] | None = None,
    *,
    input_map: TemplatedText | str | None = None,
    output_map: TemplatedText | str | None = None,
    state_binding: StateBinding | None = None,
    conversions: list[ConversionLine] | None = None,
    tags: list[str] | None = None,
    enforce_tier: bool = True,
    seed: None = None,
) -> tuple[Any, PresetBody, FleetResult, CreateCrossReferences]: ...


@overload
async def _create_preset_core(
    name: str,
    base_tool: str,
    description: str,
    fixed_kwargs: dict[str, Any],
    extensions: list[list[ExtensionElement]],
    output_schema: TemplatedText | dict[str, Any] | None,
    input_schema: TemplatedText | dict[str, Any] | None = None,
    *,
    input_map: TemplatedText | str | None = None,
    output_map: TemplatedText | str | None = None,
    state_binding: StateBinding | None = None,
    conversions: list[ConversionLine] | None = None,
    tags: list[str] | None = None,
    enforce_tier: bool = True,
    seed: PresetSeed,
) -> tuple[Any, PresetBody, FleetResult, None]: ...


async def _create_preset_core(
    name: str,
    base_tool: str,
    description: str,
    fixed_kwargs: dict[str, Any],
    extensions: list[list[ExtensionElement]],
    output_schema: TemplatedText | dict[str, Any] | None,
    input_schema: TemplatedText | dict[str, Any] | None = None,
    *,
    input_map: TemplatedText | str | None = None,
    output_map: TemplatedText | str | None = None,
    state_binding: StateBinding | None = None,
    conversions: list[ConversionLine] | None = None,
    tags: list[str] | None = None,
    enforce_tier: bool = True,
    seed: PresetSeed | None = None,
) -> tuple[Any, PresetBody, FleetResult, CreateCrossReferences | None]:
    """The reusable create path shared by the create door and the seed applier.

    The name's law → the body's model → the refusal of a taken name → base rule → combo/schema/bind +
    input-schema + write-validator validation → reference check → (optional)
    registration-tier fence (:func:`checked_create_body`) → store check → (a request's) the read of every active body in
    the creator's reach for the record view → the binding save region (admit, attach) around
    the locked name claim (:func:`_claim_preset_name`: store write THEN register) → one
    ``list_changed`` → the bus rebind fan-out. Returns the store record, the
    body it stores, the per-worker fleet report and, but for a ``seed``, the record view's
    ``uses`` / ``used_by``.

    Every read and check up to the store check runs before the first write. The document
    save rules then open the binding save region: the binding is validated without writing,
    its templates are attached, and the locked name claim runs inside the region, so a
    refusal attaches nothing and a claim or store failure detaches what this save attached.

    EVERY door that creates a preset flows through here — the HTTP create operation, the
    in-process facet ``instance.app.presets.create`` and the declared-seed applier — so
    the fleet-wide per-name serialization the claim holds covers all three.

    ``enforce_tier`` runs the caller-authorization fence (create's door behavior); the
    seed applier passes ``False`` — a platform seed has no caller to fence and runs the
    identical content path otherwise (no logic duplicated between the two). ``tags`` labels
    version 1 in the SAME store commit (``None`` is the door's untagged create).
    ``seed`` is the declared seed the create writes: its record is the deployment's
    (:func:`seeded_preset_ownership`), its name is refused only where a bound tool holds it, and
    another record stored under it gives it up. A request's create is owned by the acting
    principal (:func:`requested_preset_ownership`).
    """
    body, composed = await checked_create_body(
        name,
        {
            "base_tool": base_tool,
            "description": description,
            "fixed_kwargs": fixed_kwargs,
            "extensions": extensions,
            "output_schema": output_schema,
            "input_schema": input_schema,
            "input_map": input_map,
            "output_map": output_map,
            "state_binding": state_binding,
            "conversions": [] if conversions is None else conversions,
        },
        seeded=seed is not None,
        enforce_tier=enforce_tier,
    )

    # A preset needs the durable store; on a store-less deploy (the skeleton
    # database unconfigured) refuse cleanly here — the same predicate the
    # list / delete / reconcile paths gate on — rather than let create open Postgres
    # and fail with an opaque 500.
    require_versioned_store()

    # The record view's cross-references are read before the commit, so a stored row the walk
    # cannot read refuses the create instead of failing it after the row is written.
    cross = (
        await _cross_references(name, {ref.name for ref in composed if ref.registry == "tool"})
        if seed is None
        else None
    )

    # The preset document's save region at SAVE (the write of the runnable definition): a bad body
    # fails the create before any row, and the binding's attachments are kept only if the claim
    # commits.
    async with _body_save_at_door(body, name=name):
        record, census = await _claim_preset_name(name, body, tags, seed)
    await instance.app.emit_list_changed("tool")
    # The fan-out waits on every sibling worker's confirmation (a fleet-sized round trip)
    # and publishes state already committed above, so it runs with the name lock
    # RELEASED — holding it here would queue every worker's create behind one confirmation
    # wait after the write it protects has landed.
    report = await fanout._fanout_reload(name, census)
    return record, body, report, cross


@operation(
    summary="Create a preset",
    tags=["presets"],
    destructive=True,
    reload_gated=True,
    errors=[BadRequestError, ConflictError, NotFoundError, NotSupportedError, OperationFailedError, *OWNER_ACT_ERRORS],
    request_model=PresetCreate,
    response_model=PresetCreateResult,
)
async def create_preset(
    name: str,
    base_tool: str,
    description: str,
    fixed_kwargs: dict[str, Any],
    extensions: list[list[ExtensionElement]],
    output_schema: TemplatedText | dict[str, Any] | None,
    input_schema: TemplatedText | dict[str, Any] | None = None,
    input_map: PresetInputMap = None,
    output_map: PresetOutputMap = None,
    state_binding: StateBinding | None = None,
    conversions: list[ConversionLine] | None = None,
) -> dict[str, Any]:
    """Create a preset, atomically.

    The shared :func:`_create_preset_core` runs the ordered name pre-checks,
    validation, store write THEN register (rolling the row fully back on a register
    failure), one ``list_changed``, and the bus rebind fan-out. The response embeds
    the per-worker fleet report under ``fanout``.

    A preset's NAME is its identity everywhere — it IS the live tool binding, and every
    reference keys on it deliberately; there are no surrogate ids.

    A value sent as the mask a read answers, ``[secret]``, is refused: a create stores nothing it could
    stand for; send the value itself.
    """
    record, body, report, cross = await _create_preset_core(
        name,
        base_tool,
        description,
        fixed_kwargs,
        extensions,
        output_schema,
        input_schema,
        input_map=input_map,
        output_map=output_map,
        state_binding=state_binding,
        conversions=conversions,
    )
    return _create_response(
        name,
        body,
        active_version=record.active_version,
        ownership=stored_preset_ownership(record),
        report=report,
        cross=cross,
    )


async def _seed_display(seed: PresetSeed) -> _SeedDisplay | None:
    """The display fields ``seed`` declares, or ``None`` when it declares none.

    A blank ``display_name`` is refused; ``folder_path`` is resolved to a leaf folder's id, its
    missing folders created.
    """
    meta = seed.tool_meta
    if meta is None:
        return None
    from tai42_skeleton.operations.tool_meta import _clean_label, resolve_folder_path

    return _SeedDisplay(
        display_name=None if meta.display_name is None else _clean_label(meta.display_name, "display_name"),
        folder_id=None if meta.folder_path is None else await resolve_folder_path(meta.folder_path),
        tags=list(meta.tags or []),
    )


async def _seed_create(seed: PresetSeed) -> None:
    """Create a seed's preset through the shared create core (no caller fence, no record view).

    A refusal the create path answers stops the applier as :class:`PresetSeedRefusedError`.
    """
    try:
        await _create_preset_core(
            seed.name,
            seed.base_tool,
            seed.description,
            seed.fixed_kwargs,
            [],
            seed.output_schema,
            seed.input_schema,
            input_map=seed.input_map,
            output_map=seed.output_map,
            state_binding=seed.state_binding,
            conversions=seed.conversions,
            enforce_tier=False,
            seed=seed,
        )
    except OperationError as exc:
        raise PresetSeedRefusedError(
            f"preset seed {seed.name!r} cannot be created: preset {seed.name!r} over base tool "
            f"{seed.base_tool!r} — {exc.message}"
        ) from exc


async def _apply_one_seed(seed: PresetSeed) -> None:
    """Create the seed's preset unless the record this seed wrote stands under its name.

    Idempotent across boot/reload/epoch-swap and safe under concurrent fleet boot.

    The first read is the cheap fast path — every process of the deployment (each
    ``tai serve`` worker and the backend worker) runs this applier against ONE database, so
    one that misses is decided by the create's own fleet-wide per-name lock
    (:func:`_claim_preset_name`), which reads the sibling's committed record.
    """
    stored = await _stored_record_ownership(seed.name)
    if stored is None or stored.seeded_as != seed.name:
        try:
            await _seed_create(seed)
        except _SeedStoredError:
            logger.info("preset seeds: %r created concurrently by a sibling — treating as present", seed.name)
        else:
            return
    # A sibling's create fans out to the workers on the census, so in a worker booting
    # alongside, which has no row yet, the stored record may be bound by nothing, and one held as
    # conflicted may have lost its cause.
    if instance.app._tool_binding.name_holder(seed.name) is None:
        await instance.app.preset_manager.rehydrate_one(seed.name)


async def apply_preset_seeds() -> None:
    """Startup/reload/epoch-swap handler: create every declared preset seed whose record is absent.

    Registered AFTER the preset-rehydrate handler so a just-created seed is LIVE in the same
    epoch (resolvable in the tool registry) — it creates through the operations-layer internal
    path, which registers the tool. Feature-OFF is legal: with the versioned store unconfigured
    every seed logs a VISIBLE skip and nothing is touched. Any real failure raises loudly.
    Idempotent across re-runs.
    """
    seeds = instance.app.presets.seeds()
    if not seeds:
        return
    if not component_store_configured(SKELETON_COMPONENT):
        for seed in seeds:
            logger.info("preset seeds: skipping seed %r — the versioned-document store is not configured", seed.name)
        return
    for seed in seeds:
        await _apply_one_seed(seed)
