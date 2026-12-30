"""The version-write doors: save a new version, roll back to one, and set a version's tags.

Plus the shared save core that validates before it persists, and the check of a new version its dry run runs too.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from tai42_contract.manifest import ExtensionElement
from tai42_contract.ownership import OwnershipAct
from tai42_contract.presets import CarryForward, PresetBody, PresetInputMap, PresetOutputMap
from tai42_contract.presets.errors import (
    PresetActiveVersionMovedError,
    PresetNotFoundError,
    PresetVersionNotFoundError,
)
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import TemplatedText
from tai42_contract.versioning import VersionedStoreTransaction
from tai42_contract.versioning.errors import DocumentVersionNotFoundError
from tai42_contract.versioning.models import ActiveVersion
from tai42_kit.utils.unset import UNSET, without_unset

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
from tai42_skeleton.operations.holders import dropped_branch_holders, holders_refusal
from tai42_skeleton.operations.ownership_acts import OWNER_ACT_ERRORS
from tai42_skeleton.operations.presets import fanout
from tai42_skeleton.operations.presets.activation import ActivationNotAnnouncedError, announce_activation
from tai42_skeleton.operations.presets.authoring import _assert_body_accepted, _body_save_at_door
from tai42_skeleton.operations.presets.bound_route_gate import (
    PresetWrite,
    RollbackWrite,
    SaveWrite,
    assert_bound_routes_still_bind,
)
from tai42_skeleton.operations.presets.conflicted import refuse_conflicted
from tai42_skeleton.operations.presets.delete import clear_overlay_rows
from tai42_skeleton.operations.presets.models import PresetRollback, PresetVersionSave, PresetVersionTags
from tai42_skeleton.operations.presets.ownership import preset_owner_write, reached_preset
from tai42_skeleton.operations.presets.taken_name import (
    LOST_NAME_ERRORS,
    claimed_names,
    lost_name_refusal,
    refuse_taken_name,
)
from tai42_skeleton.operations.presets.views import _save_version_response
from tai42_skeleton.operations.reference_check import assert_references_resolve
from tai42_skeleton.operations.reference_graph import body_head_references
from tai42_skeleton.operations.response_models.presets import (
    PresetRollbackResult,
    PresetVersionSaveResult,
    PresetVersionTagsResult,
)
from tai42_skeleton.operations.versioning_gate import require_versioned_store
from tai42_skeleton.presets.secret_refs import keep_masked_values
from tai42_skeleton.presets.store import stored_preset_body
from tai42_skeleton.presets.version_draft import VersionDraft
from tai42_skeleton.tools.binding.branch import added_branch_names, branch_names

logger = logging.getLogger(__name__)


#: The default of a field whose ``null`` is a value of its own: a caller who leaves the field out sent none.
LEFT_OUT: Any = UNSET


def sent_version_draft(
    *,
    fixed_kwargs: dict[str, Any] | None,
    extensions: list[list[ExtensionElement]] | None,
    description: str | None,
    **clearable: Any,
) -> VersionDraft:
    """The draft of a version door's arguments, each ``clearable`` field left out where it holds the door's default."""
    return VersionDraft(
        fixed_kwargs=fixed_kwargs, extensions=extensions, description=description, **without_unset(clearable)
    )


async def active_version(name: str) -> ActiveVersion[PresetBody]:
    """Preset ``name``'s active version, read once for a write's checks; a ``404`` for a name deleted since."""
    try:
        return await instance.app.presets.get_active_versioned_body(name)
    except PresetNotFoundError as exc:
        raise NotFoundError(f"preset {name!r} not found") from exc


def _body_over(active: PresetBody, draft: VersionDraft) -> PresetBody:
    """The body ``draft`` stores over ``active``, a mask sent back read as the value it stands for.

    One the body model refuses is the mapped 400.
    """
    if draft.fixed_kwargs is not None:
        try:
            draft = replace(draft, fixed_kwargs=keep_masked_values(draft.fixed_kwargs, active.fixed_kwargs))
        except ValueError as exc:
            raise BadRequestError(f"invalid fixed_kwargs: {exc}") from exc
    return validate_body(PresetBody, draft.fields_over(active), "preset body")


async def checked_version_body(
    name: str, active: PresetBody, draft: VersionDraft, *, enforce_tier: bool = True
) -> PresetBody:
    """The body the version ``draft`` stores over ``active``, once every rule but the document's own lets it.

    The one check of the save and of its dry run, so neither lets through what the other refuses; it
    writes nothing. In order: the body model, the schema ids, the live registry's rules
    (:func:`_assert_body_accepted`), the branch names, the presets, hooks and schedules using a
    branch it drops, the conversation routes bound to the preset or to one that composes it. An input
    schema carried forward was judged at the save that sent it.
    """
    body = _body_over(active, draft)
    await _assert_version_accepted(
        name,
        body,
        SaveWrite(),
        active=active,
        judge_input_schema=not isinstance(draft.input_schema, CarryForward),
        enforce_tier=enforce_tier,
    )
    return body


async def _assert_version_accepted(
    name: str,
    body: PresetBody,
    write: PresetWrite,
    *,
    active: PresetBody,
    judge_input_schema: bool,
    enforce_tier: bool = True,
) -> None:
    """Raise unless ``write`` may make ``body`` the active version of ``name`` over ``active``, the one it replaces."""
    await assert_references_resolve(body_head_references(body))
    await _assert_body_accepted(body, name=name, judge_input_schema=judge_input_schema, enforce_tier=enforce_tier)
    await refuse_taken_name(name, body.extensions, replaces=active)
    await _refuse_dropping_a_used_branch(name, body, write, active=active)
    await assert_bound_routes_still_bind(name, body, write, active=active)


async def _refuse_dropping_a_used_branch(
    name: str, body: PresetBody, write: PresetWrite, *, active: PresetBody
) -> None:
    """Raise the 409 naming the presets, hooks and schedules using a branch ``active`` binds and ``body`` drops."""
    dropped = sorted(added_branch_names(name, active.extensions, body.extensions))
    if not dropped:
        return
    holders = await dropped_branch_holders(name, dropped)
    if holders:
        raise await holders_refusal(
            f"{write.refusal_opening(name)} drops {', '.join(map(repr, dropped))}",
            holders,
            "remove those references first",
        )


async def _clear_new_branch_rows(name: str, prior: PresetBody, body: PresetBody, tx: VersionedStoreTransaction) -> None:
    """Clear the display row under each branch name ``body`` binds on ``name`` and ``prior`` does not, within ``tx``.

    A row under a name the preset did not hold is one a tool that once held the name left, every
    other holder having been refused under the lock; the preset never inherits it.
    """
    await clear_overlay_rows(sorted(added_branch_names(name, body.extensions, prior.extensions)), tx)


async def _reload_or_undo(name: str, made: ActiveVersion[PresetBody], prior: ActiveVersion[PresetBody]) -> None:
    """Rebind ``name`` from ``made``, the version just made active; a failure re-points to ``prior`` and raises.

    The environment may have changed since the check, and the store must not name a version nothing
    here could bind. A version another write made active since stands: only ``made`` is undone. A name no
    preset holds any more, deleted or renamed since, is a 404, and nothing is undone. A branch's name
    taken since the check answers the 409 naming its holder, the version undone.

    The clients of this worker are told once the rebind was tried, a failed one included: it can
    leave the preset with no tool.
    """
    try:
        await instance.app.preset_manager.reload(name)
    except PresetNotFoundError as exc:
        raise NotFoundError(f"preset {name!r} not found") from exc
    except Exception as exc:
        try:
            await instance.app.presets.store.rollback(name, prior.version, checked=made)
        except PresetActiveVersionMovedError:
            logger.warning(
                "version %d of preset %r could not be bound; it is not undone, for another write replaced it",
                made.version,
                name,
            )
        if isinstance(exc, LOST_NAME_ERRORS):
            raise lost_name_refusal(exc) from exc
        raise
    finally:
        await instance.app.emit_list_changed("tool")


async def _save_version_core(
    name: str, draft: VersionDraft, *, tags: list[str] | None = None, enforce_tier: bool = True
) -> tuple[Any, FleetResult, list[str]]:
    """The save door's reusable save-a-new-version path.

    Read the active version, check the body ``draft`` makes over it, save THEN reload
    and tell this worker's clients (:func:`_reload_or_undo`), fan the rebind out, and announce the
    activation. Returns the new version row + the per-worker fleet report + the activation cascades' lines.

    The version stored is the body checked, and the save is held to the version it was checked over:
    where another write replaced that one meanwhile, a ``409`` that writes nothing.

    ``tags`` labels the new version in the SAME save commit (``None`` is the door's untagged save).
    ``enforce_tier`` runs the caller-authorization fence, skipped for a platform seed, which has no
    caller. A new version is the owner's act, asked before anything else is read and again under the
    record's lock, where the store write is made. The write and the rebind run under the fleet-wide lock
    over the preset's name and every branch the body composes, the list asked again under it. A branch
    the body binds and the prior version did not starts with no display row.
    """
    store = instance.app.presets.store
    await reached_preset(name, OwnershipAct.NEW_VERSION)
    refuse_conflicted(name)
    prior = await active_version(name)
    body = await checked_version_body(name, prior.body, draft, enforce_tier=enforce_tier)

    # A binding the draft sent is validated without writing, its named templates attach, and they are
    # kept only if the row write and the reload complete, so a bad edit or a failed reload persists nothing.
    async with (
        _body_save_at_door(draft.admitted(body), name=name),
        claimed_names([name, *branch_names(name, body.extensions)], name, body.extensions, replaces=prior.body),
    ):
        # Before the store write: the save+reload below is the local apply the fan-out's own
        # census would be taken after.
        census = await fanout._census_at_start(fanout._RELOAD_OP)
        try:
            async with (
                preset_owner_write(name, OwnershipAct.NEW_VERSION),
                instance.app.versioning.store.transaction() as tx,
            ):
                row = await store.save_version(
                    name,
                    fixed_kwargs=body.fixed_kwargs,
                    extensions=body.extensions,
                    output_schema=body.output_schema,
                    description=body.description,
                    input_schema=body.input_schema,
                    input_map=body.input_map,
                    output_map=body.output_map,
                    state_binding=body.state_binding,
                    tags=tags,
                    checked=prior,
                    tx=tx,
                )
                await _clear_new_branch_rows(name, prior.body, body, tx)
        except PresetNotFoundError as exc:
            raise NotFoundError(f"preset {name!r} not found") from exc
        except PresetActiveVersionMovedError as exc:
            raise ConflictError(str(exc)) from exc
        await _reload_or_undo(name, ActiveVersion(record_id=prior.record_id, version=row.version, body=body), prior)

    report = await fanout._fanout_reload(name, census)
    notes = await announce_activation(name, body.base_tool, row.version)
    return row, report, notes


@operation(
    summary="Save a new preset version",
    tags=["presets"],
    destructive=True,
    reload_gated=True,
    errors=[
        ActivationNotAnnouncedError,
        BadRequestError,
        ConflictError,
        NotFoundError,
        OperationFailedError,
        *OWNER_ACT_ERRORS,
    ],
    request_model=PresetVersionSave,
    response_model=PresetVersionSaveResult,
)
async def save_version(
    name: str,
    fixed_kwargs: dict[str, Any] | None = None,
    extensions: list[list[ExtensionElement]] | None = None,
    output_schema: TemplatedText | dict[str, Any] | None = LEFT_OUT,
    description: str | None = None,
    input_schema: TemplatedText | dict[str, Any] | None = LEFT_OUT,
    input_map: PresetInputMap = LEFT_OUT,
    output_map: PresetOutputMap = LEFT_OUT,
    state_binding: StateBinding | None = LEFT_OUT,
) -> dict[str, Any]:
    """Save a new version, then reload and fan out.

    A field left out keeps the active version's value. ``null`` clears ``output_schema``,
    ``input_schema``, ``input_map``, ``output_map`` and ``state_binding``; ``[]`` clears ``extensions``.
    A stored credential a read answers masked keeps its value where the mask is sent back in its place.

    409 if the record is conflicted or another write replaced the version this one was checked over,
    404 for an absent name. The clients of this worker are told once, whatever the version changed. The
    response embeds the per-worker fleet report under ``fanout`` and the activation cascades' lines
    under ``notes``.
    """
    row, report, notes = await _save_version_core(
        name,
        sent_version_draft(
            fixed_kwargs=fixed_kwargs,
            extensions=extensions,
            description=description,
            output_schema=output_schema,
            input_schema=input_schema,
            input_map=input_map,
            output_map=output_map,
            state_binding=state_binding,
        ),
    )
    return _save_version_response(row, report, notes)


@operation(
    summary="Roll a preset back to a version",
    tags=["presets"],
    destructive=True,
    reload_gated=True,
    errors=[
        ActivationNotAnnouncedError,
        BadRequestError,
        ConflictError,
        NotFoundError,
        OperationFailedError,
        *OWNER_ACT_ERRORS,
    ],
    request_model=PresetRollback,
    response_model=PresetRollbackResult,
)
async def rollback_preset(name: str, version: int) -> dict[str, Any]:
    """Re-point the active version then reload and fan out.

    409 if the record is conflicted or another write replaced the active version meanwhile, 404 for
    an absent name or version, 400 if the target version cannot bind against the current live
    registry. The response embeds the per-worker fleet report under ``fanout`` and the activation
    cascades' lines under ``notes``. The owner's act: the
    re-point is a new active version, made under the record's lock. The write and the rebind run under
    the fleet-wide lock over the preset's name and every branch the body composes, the list asked again
    under it.
    """
    store = instance.app.presets.store
    await reached_preset(name, OwnershipAct.NEW_VERSION)
    refuse_conflicted(name)
    prior = await active_version(name)

    # Rollback has NO carry-forward: read the TARGET version body and validate THAT
    # against the CURRENT live registry (a base tool or extension it named may have
    # been removed since the version was authored), so a rollback to an unbindable
    # version is a 400 that commits nothing rather than a bricking re-point.
    try:
        target = await store.get_version(name, version)
    except PresetVersionNotFoundError as exc:
        raise NotFoundError(f"preset {name!r} has no version {version}") from exc
    target_body = stored_preset_body(target.body)
    await _assert_version_accepted(
        name, target_body, RollbackWrite(version), active=prior.body, judge_input_schema=False
    )
    # A rollback ACTIVATES the target version's body and its own door binding, so the document
    # rules run over it and its binding is admitted and attached exactly as create and
    # save-version do (templates detached since the version was authored are re-attached, and
    # detached again if the rollback does not complete); a binding whose templates are gone is a
    # loud 4xx that re-points nothing.
    async with (
        _body_save_at_door(target_body, name=name),
        claimed_names(
            [name, *branch_names(name, target_body.extensions)],
            name,
            target_body.extensions,
            replaces=prior.body,
        ),
    ):
        # Pinned before the rollback+reload local apply — see :func:`_census_at_start`.
        census = await fanout._census_at_start(fanout._RELOAD_OP)
        try:
            async with (
                preset_owner_write(name, OwnershipAct.NEW_VERSION),
                instance.app.versioning.store.transaction() as tx,
            ):
                record = await store.rollback(name, version, checked=prior, tx=tx)
                await _clear_new_branch_rows(name, prior.body, target_body, tx)
        except PresetActiveVersionMovedError as exc:
            raise ConflictError(str(exc)) from exc
        await _reload_or_undo(name, ActiveVersion(record_id=prior.record_id, version=version, body=target_body), prior)

    # The per-worker report (mirrors the template writers) is the read-your-writes barrier proving
    # the rolled-back version reached every worker.
    report = await fanout._fanout_reload(name, census)
    notes = await announce_activation(name, target_body.base_tool, record.active_version)
    return {"name": name, "active_version": record.active_version, "fanout": fleet_fanout(report), "notes": notes}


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
