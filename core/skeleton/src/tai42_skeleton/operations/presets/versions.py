"""The version-write doors: save a new version, roll back to one, and set a version's tags.

Plus the shared save core that validates before it persists.
"""

from __future__ import annotations

import sys
from typing import Any

from tai42_contract.manifest import ExtensionElement
from tai42_contract.ownership import OwnershipAct
from tai42_contract.presets import CARRY_FORWARD, CarryForward, PresetBody, PresetInputMap, PresetOutputMap
from tai42_contract.presets.errors import PresetNotFoundError, PresetVersionNotFoundError
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import TemplatedText
from tai42_contract.versioning.errors import DocumentVersionNotFoundError

from tai42_skeleton.app import instance
from tai42_skeleton.app.bus import FleetResult
from tai42_skeleton.operations import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    operation,
)
from tai42_skeleton.operations._broadcast import fleet_fanout
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.errors import OperationFailedError
from tai42_skeleton.operations.ownership_acts import OWNER_ACT_ERRORS
from tai42_skeleton.operations.presets import fanout
from tai42_skeleton.operations.presets.authoring import (
    _assert_body_binds,
    _body_save_at_door,
    _enforce_registration_tier,
    _input_schema_authoring_error,
    _write_validator_error,
)
from tai42_skeleton.operations.presets.bound_route_gate import RollbackWrite, SaveWrite, assert_bound_routes_still_bind
from tai42_skeleton.operations.presets.conflicted import refuse_conflicted
from tai42_skeleton.operations.presets.models import PresetRollback, PresetVersionSave, PresetVersionTags
from tai42_skeleton.operations.presets.ownership import preset_owner_write, reached_preset
from tai42_skeleton.operations.presets.views import _save_version_response, _wire_snapshot
from tai42_skeleton.operations.reference_check import assert_references_resolve
from tai42_skeleton.operations.reference_graph import (
    assert_blob_references_resolve,
    base_reference,
    body_head_references,
)
from tai42_skeleton.operations.response_models.presets import (
    PresetRollbackResult,
    PresetVersionSaveResult,
    PresetVersionTagsResult,
)
from tai42_skeleton.operations.versioning_gate import require_versioned_store
from tai42_skeleton.presets.store import stored_preset_body

# This submodule's own package generation, captured at import time (a reload builds a
# fresh package + submodules together, so each generation's submodule reads its OWN
# package). ``_agent_authoring_error`` is read through it at call time, so a test's
# ``monkeypatch.setattr`` on the package attribute is honored.
_pkg = sys.modules["tai42_skeleton.operations.presets"]


def _effective_version_body(
    active: PresetBody,
    *,
    fixed_kwargs: dict[str, Any] | None,
    extensions: list[list[ExtensionElement]] | None,
    output_schema: TemplatedText | dict[str, Any] | None,
    output_schema_provided: bool,
    description: str | None,
    input_schema: TemplatedText | dict[str, Any] | CarryForward | None,
    input_map: TemplatedText | str | CarryForward | None,
    output_map: TemplatedText | str | CarryForward | None,
) -> PresetBody:
    """The EFFECTIVE new body under the carry-forward sentinels.

    Omitted → carry the active value; an explicit value — including a clearing
    ``[]`` or ``None`` — wins. The store applies the same rule on write; this mirrors it for
    pre-write validation, so the map pairing rule and the dry-run bake judge the body that
    will bind. The composed body is validated by the model, its refusal the mapped 400.
    ``description`` is editable per version under the None-carry sentinel; the resulting
    value is checked by the body rule at the write.
    """
    return validate_body(
        PresetBody,
        {
            "base_tool": active.base_tool,
            "description": active.description if description is None else description,
            "fixed_kwargs": active.fixed_kwargs if fixed_kwargs is None else fixed_kwargs,
            "extensions": active.extensions if extensions is None else extensions,
            "output_schema": active.output_schema if not output_schema_provided else output_schema,
            "input_schema": active.input_schema if isinstance(input_schema, CarryForward) else input_schema,
            "input_map": active.input_map if isinstance(input_map, CarryForward) else input_map,
            "output_map": active.output_map if isinstance(output_map, CarryForward) else output_map,
            # A version edit never changes the binding, so the write validator judges the active one —
            # the same body create's validator sees, never a binding-less stand-in.
            "state_binding": active.state_binding,
        },
        "preset body",
    )


async def _validate_version_body(
    name: str,
    body: PresetBody,
    *,
    input_schema: TemplatedText | dict[str, Any] | CarryForward | None,
    fixed_kwargs_provided: bool,
) -> None:
    """Run the SAME validate-before-commit chain create runs over the effective new body.

    A bad edit is a 400 that commits nothing (never a version that can never
    bind, which would brick the preset into delete-only): base and schema-id references →
    authoring gate (only when ``fixed_kwargs`` was provided) → combo registry →
    output schema → the map rules and the extensions presenting the input schema →
    dry-run bake → input-schema support (only when explicitly
    provided; a carried-forward schema was vetted at its own authoring) → write
    validator → reference check of the body (carried-forward ``fixed_kwargs``
    included: the write activates the body). Raises the mapped 400.
    """
    await assert_references_resolve(body_head_references(body))
    # Read the authoring gate through the package object so a monkeypatch bites.
    if fixed_kwargs_provided:
        authoring_error = await _pkg._agent_authoring_error(body.base_tool, body.fixed_kwargs)
        if authoring_error is not None:
            raise BadRequestError(authoring_error)
    await _assert_body_binds(body, name=name)
    if not isinstance(input_schema, CarryForward):
        input_schema_error = _input_schema_authoring_error(body)
        if input_schema_error is not None:
            raise BadRequestError(input_schema_error)
    write_validator_error = await _write_validator_error(body)
    if write_validator_error is not None:
        raise BadRequestError(write_validator_error)
    await assert_blob_references_resolve(
        base_reference(body.base_tool), body.base_tool, body.fixed_kwargs, "fixed_kwargs", body_root=True
    )


async def _save_version_core(
    name: str,
    *,
    fixed_kwargs: dict[str, Any] | None,
    extensions: list[list[ExtensionElement]] | None,
    output_schema: TemplatedText | dict[str, Any] | None,
    output_schema_provided: bool,
    description: str | None,
    input_schema: TemplatedText | dict[str, Any] | CarryForward | None = CARRY_FORWARD,
    input_map: TemplatedText | str | CarryForward | None = CARRY_FORWARD,
    output_map: TemplatedText | str | CarryForward | None = CARRY_FORWARD,
    state_binding: StateBinding | CarryForward | None = CARRY_FORWARD,
    tags: list[str] | None = None,
    enforce_tier: bool = True,
) -> tuple[Any, FleetResult]:
    """The save door's reusable save-a-new-version path.

    Read the active body, resolve the carry-forward sentinels, run create's
    validation over the effective new body, (optionally) fence on the base tool's
    authoring tier, save THEN reload (re-pointing the active version back on a
    residual register failure), guard the ``list_changed`` emit on a real
    wire/extension change, and fan the rebind out. Returns the new version row +
    the per-worker fleet report.

    ``input_schema``, ``input_map`` and ``output_map`` carry forward by default (the save door's
    behavior). ``tags`` labels the new version in the SAME save commit (``None`` is the door's
    untagged save).
    ``enforce_tier`` runs the caller-authorization fence. A new version is the owner's act,
    asked before anything else is read and again under the record's lock, where the store write is made.
    """
    store = instance.app.presets.store
    await reached_preset(name, OwnershipAct.NEW_VERSION)
    refuse_conflicted(name)

    # Read the active record + body BEFORE any write: the carried-forward base tool
    # + description come from it, the prior active version is captured for the
    # residual-failure re-point, and it gives the 404 for a name deleted since.
    try:
        prior_record = await store.get_preset(name)
        active = await store.get_active_body(name)
    except PresetNotFoundError as exc:
        raise NotFoundError(f"preset {name!r} not found") from exc

    new_body = _effective_version_body(
        active,
        fixed_kwargs=fixed_kwargs,
        extensions=extensions,
        output_schema=output_schema,
        output_schema_provided=output_schema_provided,
        description=description,
        input_schema=input_schema,
        input_map=input_map,
        output_map=output_map,
    )
    await _validate_version_body(
        name, new_body, input_schema=input_schema, fixed_kwargs_provided=fixed_kwargs is not None
    )
    # Referential integrity: every conversation route bound to this preset, or to a preset composing
    # it, must still bind against the new version — judged before the write, so a save that would
    # strand a route is a 409 that commits nothing.
    await assert_bound_routes_still_bind(name, new_body, SaveWrite())
    # Registration-tier fence: the tier is the CURRENT preset's base tool,
    # so editing a fenced base tool's preset is admin-fenced too. Skipped for a platform
    # seed (``enforce_tier=False``) — no caller to fence. It runs before the save region so a
    # fenced edit attaches nothing.
    if enforce_tier:
        await _enforce_registration_tier(new_body.base_tool)

    # The preset document's save rules over the new body, exactly as create runs them. Only a
    # NEWLY provided binding opens a save region — it is validated without writing, its named
    # templates attach, and they are kept only if the row write and reload complete, so a bad
    # edit or a failed reload persists nothing. A carried-forward binding was vetted at its own
    # save; an explicit ``null`` clears and attaches nothing.
    async with _body_save_at_door(
        new_body.model_copy(
            update={"state_binding": state_binding if isinstance(state_binding, StateBinding) else None}
        ),
        name=name,
    ):
        # Snapshot the OLD wire tool + its extension combos BEFORE the store write —
        # reload tears the old tool down, and after the write the active body already
        # holds the new value.
        old_extensions = active.extensions
        old_wire = await _wire_snapshot(name)
        prior_active = prior_record.active_version
        # Same pre-write point, for the same reason: the save+reload below is the local
        # apply the fan-out's own census would be taken after.
        census = await fanout._census_at_start(fanout._RELOAD_OP)

        try:
            async with preset_owner_write(name, OwnershipAct.NEW_VERSION):
                row = await store.save_version(
                    name,
                    fixed_kwargs=fixed_kwargs,
                    extensions=extensions,
                    output_schema=output_schema if output_schema_provided else CARRY_FORWARD,
                    description=description,
                    input_schema=input_schema,
                    input_map=input_map,
                    output_map=output_map,
                    state_binding=state_binding,
                    tags=tags,
                )
        except PresetNotFoundError as exc:
            raise NotFoundError(f"preset {name!r} not found") from exc

        # A residual re-register failure (the environment changed after the pre-write
        # validation) re-points the store's active version back to the prior one so the
        # committed row stays as inert history and store + live never diverge, then
        # re-raises loudly; the emit below is never reached, so a failed save fires
        # nothing.
        try:
            await instance.app.preset_manager.reload(name)
        except Exception:
            await store.rollback(name, prior_active)
            raise

    new_actual_extensions = (await store.get_active_body(name)).extensions
    new_wire = await _wire_snapshot(name)
    if old_wire != new_wire or old_extensions != new_actual_extensions:
        await instance.app.emit_list_changed("tool")
    # The rebind fans out regardless of the emit guard: siblings must re-read the
    # active body even when the wire tool is byte-identical (a baked VALUE changed).
    report = await fanout._fanout_reload(name, census)
    return row, report


@operation(
    summary="Save a new preset version",
    tags=["presets"],
    destructive=True,
    reload_gated=True,
    errors=[BadRequestError, ConflictError, NotFoundError, OperationFailedError, *OWNER_ACT_ERRORS],
    request_model=PresetVersionSave,
    response_model=PresetVersionSaveResult,
)
async def save_version(
    name: str,
    fixed_kwargs: dict[str, Any] | None,
    extensions: list[list[ExtensionElement]] | None,
    output_schema: TemplatedText | dict[str, Any] | None,
    output_schema_provided: bool,
    description: str | None,
    input_schema: TemplatedText | dict[str, Any] | None = None,
    input_schema_provided: bool = False,
    input_map: PresetInputMap = None,
    input_map_provided: bool = False,
    output_map: PresetOutputMap = None,
    output_map_provided: bool = False,
    state_binding: StateBinding | None = None,
    state_binding_provided: bool = False,
) -> dict[str, Any]:
    """Save a new version (carry-forward sentinels on omitted fields) then reload and fan out.

    409 if the record is conflicted, 404 for an absent name. The ``list_changed``
    emit is GUARDED on a real change to the serialized wire tool OR its extension
    combos. The response embeds the per-worker fleet report under ``fanout``.
    """
    # ``input_schema`` mirrors ``output_schema``'s presence flag: an ABSENT field carries
    # the active value forward (the ``CARRY_FORWARD`` sentinel the core accepts), a PRESENT
    # one — including an explicit ``null`` that clears — is the deliberate value the store
    # persists.
    row, report = await _save_version_core(
        name,
        fixed_kwargs=fixed_kwargs,
        extensions=extensions,
        output_schema=output_schema,
        output_schema_provided=output_schema_provided,
        description=description,
        input_schema=input_schema if input_schema_provided else CARRY_FORWARD,
        input_map=input_map if input_map_provided else CARRY_FORWARD,
        output_map=output_map if output_map_provided else CARRY_FORWARD,
        state_binding=state_binding if state_binding_provided else CARRY_FORWARD,
    )
    return _save_version_response(row, report)


@operation(
    summary="Roll a preset back to a version",
    tags=["presets"],
    destructive=True,
    reload_gated=True,
    errors=[BadRequestError, ConflictError, NotFoundError, OperationFailedError, *OWNER_ACT_ERRORS],
    request_model=PresetRollback,
    response_model=PresetRollbackResult,
)
async def rollback_preset(name: str, version: int) -> dict[str, Any]:
    """Re-point the active version then reload and fan out.

    409 if the record is conflicted, 404 for an absent name or version, 400 if
    the target version cannot bind against the current live registry. The
    response embeds the per-worker fleet report under ``fanout``. The owner's act: the
    re-point is a new active version, made under the record's lock.
    """
    store = instance.app.presets.store
    await reached_preset(name, OwnershipAct.NEW_VERSION)
    refuse_conflicted(name)

    try:
        prior_record = await store.get_preset(name)
        old_extensions = (await store.get_active_body(name)).extensions
    except PresetNotFoundError as exc:
        raise NotFoundError(f"preset {name!r} not found") from exc
    old_wire = await _wire_snapshot(name)

    # Rollback has NO carry-forward: read the TARGET version body and validate THAT
    # against the CURRENT live registry (a base tool or extension it named may have
    # been removed since the version was authored), so a rollback to an unbindable
    # version is a 400 that commits nothing rather than a bricking re-point.
    try:
        target = await store.get_version(name, version)
    except PresetVersionNotFoundError as exc:
        raise NotFoundError(f"preset {name!r} has no version {version}") from exc
    target_body = stored_preset_body(target.body)
    await assert_references_resolve(body_head_references(target_body))
    await _assert_body_binds(target_body, name=name)
    write_validator_error = await _write_validator_error(target_body)
    if write_validator_error is not None:
        raise BadRequestError(write_validator_error)
    await assert_blob_references_resolve(
        base_reference(target_body.base_tool),
        target_body.base_tool,
        target_body.fixed_kwargs,
        "fixed_kwargs",
        body_root=True,
    )
    # Referential integrity: every conversation route bound to this preset, or to a preset composing
    # it, must still bind against the version rolled back to — judged before the re-point, so a
    # rollback that would strand a route is a 409 that re-points nothing.
    await assert_bound_routes_still_bind(name, target_body, RollbackWrite(version))
    # Registration-tier fence: the tier is the target body's base tool.
    await _enforce_registration_tier(target_body.base_tool)
    # A rollback ACTIVATES the target version's body and its own door binding, so the document
    # rules run over it and its binding is admitted and attached exactly as create and
    # save-version do (templates detached since the version was authored are re-attached, and
    # detached again if the rollback does not complete); a binding whose templates are gone is a
    # loud 4xx that re-points nothing.
    async with _body_save_at_door(target_body, name=name):
        prior_active = prior_record.active_version
        # Pinned before the rollback+reload local apply — see :func:`_census_at_start`.
        census = await fanout._census_at_start(fanout._RELOAD_OP)
        async with preset_owner_write(name, OwnershipAct.NEW_VERSION):
            record = await store.rollback(name, version)

        # Residual re-register failure: re-point the active version back to the prior
        # one so store + live never diverge, then re-raise loudly.
        try:
            await instance.app.preset_manager.reload(name)
        except Exception:
            await store.rollback(name, prior_active)
            raise

    new_extensions = (await store.get_active_body(name)).extensions
    new_wire = await _wire_snapshot(name)
    if old_wire != new_wire or old_extensions != new_extensions:
        await instance.app.emit_list_changed("tool")
    # The rebind fans out regardless of the emit guard: siblings must re-read the
    # active body even when the wire tool is byte-identical (a baked VALUE changed).
    report = await fanout._fanout_reload(name, census)
    # Embed the per-worker rebind fan-out report (mirrors the template writers): the
    # read-your-writes barrier proving the rolled-back version reached every worker.
    return {"name": name, "active_version": record.active_version, "fanout": fleet_fanout(report)}


@operation(
    summary="Set a preset version's tags",
    tags=["presets"],
    destructive=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=PresetVersionTags,
    response_model=PresetVersionTagsResult,
)
async def set_preset_version_tags(name: str, version: str, tags: list[str]) -> dict[str, Any]:
    """Replace one version's ``tags`` annotation.

    Tags are labels on an immutable version body, so this edits only the
    annotation and never rebinds the live tool (no reload / no fan-out). 404 for
    an unknown preset or version; a 501 ``NotSupportedError``
    (versioning-not-configured) on a store-less deploy, exactly as the create
    route refuses. The owner's edit, made under the record's lock.
    """
    try:
        version_num = int(version)
    except ValueError as exc:
        raise BadRequestError("version must be an integer") from exc

    require_versioned_store()

    try:
        async with preset_owner_write(name, OwnershipAct.EDIT):
            await instance.app.presets.set_version_tags(name, version_num, tags)
    except DocumentVersionNotFoundError as exc:
        raise NotFoundError(f"preset {name!r} has no version {version_num}") from exc
    return {"name": name, "version": version_num, "tags": tags}
