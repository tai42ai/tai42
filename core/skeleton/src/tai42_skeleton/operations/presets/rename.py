"""The rename door: rename a preset (its name IS its live tool) and the branch tools it binds."""

from __future__ import annotations

import logging
from typing import Any, NoReturn, cast

from tai42_contract.ownership import OwnershipAct
from tai42_contract.presets import PRESET_KIND, PresetBody
from tai42_contract.presets.errors import PresetActiveVersionMovedError, PresetNotFoundError
from tai42_contract.tools import ToolRenameCascade
from tai42_contract.versioning import VersionedStoreTransaction
from tai42_contract.versioning.models import ActiveVersion, DocumentRecord
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.access_control.principals_mixin import SharedPrincipalGuard
from tai42_skeleton.app import instance
from tai42_skeleton.operations._broadcast import fleet_fanout
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError, OperationFailedError
from tai42_skeleton.operations.holders import rename_holders
from tai42_skeleton.operations.live_config import live_judged_config
from tai42_skeleton.operations.ownership_acts import OWNER_ACT_ERRORS
from tai42_skeleton.operations.presets import fanout
from tai42_skeleton.operations.presets.authoring import _enforce_registration_tier
from tai42_skeleton.operations.presets.conflicted import renamed_unbound
from tai42_skeleton.operations.presets.models import PresetRename
from tai42_skeleton.operations.presets.read import require_preset
from tai42_skeleton.operations.presets.taken_name import (
    LOST_NAME_ERRORS,
    claimed_names,
    lost_name_refusal,
    refuse_taken_name,
)
from tai42_skeleton.operations.presets.versions import active_version
from tai42_skeleton.operations.response_models.presets import PresetRenameResult
from tai42_skeleton.ownership.end_rows import move_name_in_open_ends_on
from tai42_skeleton.ownership.holders import holders_refusal
from tai42_skeleton.ownership.owner_write import record_held
from tai42_skeleton.presets.manager import preset_name_refusal
from tai42_skeleton.presets.ownership import preset_owner_write
from tai42_skeleton.presets.store import stored_preset_ownership
from tai42_skeleton.tools.binding.branch import renamed_branches
from tai42_skeleton.versioning.transaction import PgTransaction

logger = logging.getLogger(__name__)


async def _move(name: str, new_name: str, checked: ActiveVersion[PresetBody]) -> DocumentRecord:
    """Move the store key as the owner's edit, under the record's lock.

    Held to ``checked``, the active version the names were composed from: one replaced since is the
    mapped 409, and nothing moves.
    """
    # The pre-checks make the typed conflicts race-window catches, mapped exactly as create maps
    # its post-write errors.
    try:
        async with preset_owner_write(name, OwnershipAct.EDIT):
            return await instance.app.presets.store.rename_preset(name, new_name, checked=checked)
    except PresetNotFoundError as exc:
        raise NotFoundError(f"preset {name!r} not found") from exc
    except PresetActiveVersionMovedError as exc:
        raise ConflictError(str(exc)) from exc
    except LOST_NAME_ERRORS as exc:
        raise lost_name_refusal(exc) from exc


async def _rebind_new_then_drop_old(
    mgr: Any,
    name: str,
    new_name: str,
    branch_pairs: list[tuple[str, str]],
    *,
    checked: ActiveVersion[PresetBody],
    unbound: bool,
) -> Any:
    """The local apply of a rename, NEW FIRST. Called under the lock over every name it moves.

    Move the store key, bind ``new_name`` from the moved row's active body (compensating by re-pointing the
    store back on a re-register failure so store + live never diverge), run every rename cascade for the
    preset and each extension branch pair (undoing the rename when one raises), let the OLD name go
    — the point of no return — then re-key the tool_meta overlay of ``name`` and of its extension
    branches; ``branch_pairs`` is each branch the body composes under ``name`` with its name under
    ``new_name``. ``checked`` is the version the move is held to (:func:`_move`). ``unbound`` is a record
    bound as no preset: it pairs no branch, and a name another tool holds is that tool's, so nothing
    kept against it moves. Returns the moved store record; raises the mapped 409s and a cascade
    failure's 500.
    """
    record = await _move(name, new_name, checked)

    # Local apply, NEW FIRST: bind ``new_name`` from the moved store row's active body.
    # Reload-before-remove keeps every call resolvable — during the window BOTH names
    # are bound and the old binding still works (its baked spec is in-memory, its base
    # tool untouched). On a re-register failure, compensate by re-pointing the store
    # back so store + live never diverge, then surface loudly; the OLD binding was
    # never touched, so the preset stays fully live under its old name.
    try:
        await mgr.reload(new_name)
    except Exception as reload_exc:
        try:
            await _move_back(new_name, name)
        except Exception as compensate_exc:
            logger.exception("failed to re-point store row for preset %r after a rename re-register failure", name)
            raise compensate_exc from reload_exc
        if isinstance(reload_exc, LOST_NAME_ERRORS):
            raise lost_name_refusal(reload_exc) from reload_exc
        raise
    if not unbound:
        pairs = [(name, new_name), *branch_pairs]
    elif instance.app._tool_binding.name_holder(name) is None:
        pairs = [(name, new_name)]
    else:
        pairs = []

    # The cascades run once the new name is bound (the new branch names are only real then)
    # and before the old name is let go, so a cascade raising is still undone.
    await run_rename_cascades(name, new_name, pairs)

    # Then let the OLD name go: its binding torn down, or its conflict forgotten. A failure here
    # leaves BOTH names bound (old is stale-but-functional: its baked spec is in-memory and its
    # base tool is untouched); it re-raises loudly and ``reload_config`` is the documented recovery
    # (rehydration rebuilds from the store, which now knows only ``new_name``). The store move is
    # never unwound here — ``new_name`` is live and correct.
    await mgr.remove(name)

    # Re-key the tool_meta overlay AFTER the versioned rename's rollback window has
    # closed (after ``mgr.remove`` — the point past which the rename is never
    # unwound). An overlay re-keyed earlier would be stranded under the new name if a
    # reload failure rolled the versioned store back to the old name. Every row moves in one
    # transaction, each onto a clean slate; a name bound now that no row moves to is
    # cleared of the row a tool that once held it left. A failure here raises loudly, leaving only
    # dangling old-name rows that the next claim reclaims.
    # The branch rows move with it: each branch pairs with its name under the new name, both
    # composed from the one body the move was held to.
    meta_store = instance.app.tool_meta.store
    async with instance.app.versioning.store.transaction() as tx:
        for old, new in pairs:
            await meta_store.rename_tool(old, new, tx=tx)
        for unpaired in [new_name, *(new for _, new in branch_pairs)][len(pairs) :]:
            await meta_store.delete_meta(unpaired, tx=tx)
    return record


async def _move_back(new_name: str, name: str) -> None:
    """Re-point the record moved to ``new_name`` to ``name``, by the store alone: another tool may hold ``name``."""
    async with (
        record_held(PRESET_KIND, new_name) as share,
        instance.app.versioning.store.transaction() as tx,
    ):
        record = await instance.app.versioning.store.rename("preset", new_name, name, tx=tx)
        await move_in_open_ends(share, tx, record, new_name)


async def move_in_open_ends(
    share: SharedPrincipalGuard | None, tx: VersionedStoreTransaction, record: DocumentRecord, old_name: str
) -> None:
    """Move ``record``, re-keyed from ``old_name`` in ``tx``, in each open end of its owner, in ``tx`` too.

    ``share`` is what the record is held under; with none, no end reaches a record.
    """
    if share is None:
        return
    owner = stored_preset_ownership(record).owner
    await move_name_in_open_ends_on(cast("PgTransaction", tx).conn, owner, PRESET_KIND.key, old_name, record.name)


async def run_rename_cascades(name: str, new_name: str, pairs: list[tuple[str, str]]) -> None:
    """Call every rename cascade for each ``(old, new)`` tool pair, cascade outer, pair inner.

    ``pairs`` is the preset's pair, then each extension branch pair, of the record moved from ``name``
    to ``new_name``. A cascade raising undoes the move (:func:`_unwind_rename`), which raises.
    """
    applied: list[tuple[ToolRenameCascade, str, str]] = []
    for cascade in instance.app.tools.rename_cascades():
        for old, new in pairs:
            try:
                await cascade(old, new)
            except Exception as exc:
                await _unwind_rename(instance.app.preset_manager, name, new_name, applied, cause=exc, failed=(old, new))
            applied.append((cascade, old, new))


async def _unwind_rename(
    mgr: Any,
    name: str,
    new_name: str,
    applied: list[tuple[ToolRenameCascade, str, str]],
    *,
    cause: Exception,
    failed: tuple[str, str],
) -> NoReturn:
    """Undo a rename whose cascade ``failed`` raised ``cause``, then raise the cascade's message as a 500.

    Calls every ``applied`` cascade back with the names swapped (latest first), unbinds ``new_name`` and
    re-points the store record to ``name``. The undo stops at the first step that raises: that failure is
    logged with its traceback and raised, naming the step, chained to the undo step's exception.
    """
    head = (
        f"preset {name!r} cannot be renamed — a rename cascade failed for {failed[0]!r} -> {failed[1]!r}: "
        f"{error_text(cause)}"
    )
    step = ""
    try:
        for cascade, old, new in reversed(applied):
            step = f"re-keying {new!r} back to {old!r}"
            await cascade(new, old)
        step = f"unbinding {new_name!r}"
        await mgr.remove(new_name)
        step = f"re-pointing the record to {name!r}"
        await _move_back(new_name, name)
    except Exception as undo_exc:
        logger.exception("rename of preset %r could not be undone at %s", name, step)
        raise OperationFailedError(f"{head}; the undo stopped at {step}: {error_text(undo_exc)}") from undo_exc
    raise OperationFailedError(head) from cause


@operation(
    summary="Rename a preset",
    tags=["presets"],
    destructive=True,
    reload_gated=True,
    errors=[BadRequestError, ConflictError, NotFoundError, OperationFailedError, *OWNER_ACT_ERRORS],
    request_model=PresetRename,
    response_model=PresetRenameResult,
)
async def rename_preset(name: str, new_name: str) -> dict[str, Any]:
    """Rename a preset, ATOMIC (a preset's name IS its live tool name).

    Runs create's ordered name pre-checks on the NEW name and the branches the body makes under it,
    BLOCKS with a 409 listing every holder of
    the current name or one of its extension branch tools, binds the new tool, runs every rename
    cascade (a raising cascade undoes the rename and answers a 500 carrying its message) BEFORE
    tearing the old one down, fires one ``list_changed``, and fans the rebind out NEW-first then the
    old removal. The local apply, from the store move to the re-key of the overlay rows, runs under
    the fleet-wide lock over every name the preset leaves and takes, the list asked again under it, so
    a write elsewhere that would bind one of them waits and then reads what this rename stored. The
    move is held to the active version the names were composed from: where another write replaced it
    meanwhile, a 409 that moves nothing. The response embeds the primary rebind (new-name) fan-out
    report under ``fanout``; the old-name removal stays log-only.

    A conflicted preset is refused with a 409, but for one whose name another tool or a module's
    preset took: the rename frees it, and no holder is asked, since what stands under the name it
    leaves is not its own.

    A preset's NAME is its identity everywhere — it IS the live tool binding, and every
    reference (preset bodies, platform wiring, plugin holders) keys on it deliberately;
    rename integrity is enforced at THIS gate, and there are no surrogate ids.
    """
    # The new name is a live tool name + a ``{name}`` route segment, so it must be
    # tool-name-safe — the same rule create enforces. Validated FIRST, before any
    # quarantine/existence/tier check, so an invalid new name is a 400 no matter the
    # current preset's state (a missing or quarantined or fenced preset still yields
    # 400, never 404/409/403).
    name_refusal = preset_name_refusal(new_name)
    if name_refusal is not None:
        raise BadRequestError(name_refusal)
    # A no-op rename is a caller error, surfaced loudly — never a silent 200.
    if new_name == name:
        raise BadRequestError("new name must differ from the current name")

    mgr = instance.app.preset_manager
    # The owner's edit; a name out of the caller's reach (none on a store-less deploy) is a 404.
    await require_preset(name, OwnershipAct.EDIT)

    unbound = renamed_unbound(name)

    active = await active_version(name)
    # Registration-tier fence: the tier is the CURRENT preset's base tool, so
    # renaming a fenced base tool's preset is admin-fenced too. Runs BEFORE the store move.
    await _enforce_registration_tier(active.body.base_tool)
    # The branches the rename moves are the ones its body composes, the fleet's names of the preset,
    # each paired with its name under ``new_name``; the gate, the lock and the re-key share them.
    branch_pairs = renamed_branches(name, new_name, active.body.extensions)

    await refuse_taken_name(new_name, active.body.extensions)

    # Referential integrity: BLOCK (a holder is never rewritten) a rename that would strand
    # any live holder of the name or one of its branches, listing every holder so the
    # operator updates them first, before any rename cascade runs. A referee raising fails
    # the rename loudly.
    if not unbound:
        holders = await rename_holders(
            name, [old for old, _ in branch_pairs], await live_judged_config("rename_preset")
        )
        if holders:
            raise await holders_refusal(f"preset {name!r} cannot be renamed", holders, "update those references first")

    held = [name, new_name, *(branch for pair in branch_pairs for branch in pair)]
    async with claimed_names(held, new_name, active.body.extensions):
        # The pre-rename snapshot judges the RELOAD, and is the floor for the remove:
        # both halves are one rename, so a worker owed the rename from the start stays
        # owed it at the life it had then. The remove's set is WIDER — see the union
        # assembled after the reload below.
        census = await fanout._census_at_start(fanout._RELOAD_OP)
        record = await _rebind_new_then_drop_old(mgr, name, new_name, branch_pairs, checked=active, unbound=unbound)

    # A rename changes the tool listing by definition (old gone, new present).
    await instance.app.emit_list_changed("tool")
    # Fan out NEW FIRST — reload ``new_name`` on every worker BEFORE removing ``old``
    # (both briefly alive beats neither): the two are sequentially awaited confirmed
    # broadcasts, so every worker applies the reload before any is asked to remove.
    reload_report = await fanout._fanout_reload(new_name, census)
    addressed = fanout._addressed_siblings(reload_report)
    # Every worker the reload actually reached is now bound to ``new_name`` and must
    # also be told to drop the old one — including a worker that joined after the
    # snapshot (it rehydrated the OLD name before the commit and announced itself
    # after, so it holds a binding the store no longer knows).
    await fanout._fanout_remove(
        name, fanout._union_census(census, addressed, await fanout._census_at_start(fanout._REMOVE_OP))
    )
    # Embed the primary rebind fan-out report — the propagation of the NEW binding, the
    # read-your-writes barrier a deployer checks. The old-name removal is teardown and
    # stays log-only (a single ``fanout`` field mirrors the template writers exactly; a
    # rename does not invent a two-report shape).
    return {
        "name": new_name,
        "renamed_from": name,
        "active_version": record.active_version,
        "fanout": fleet_fanout(reload_report),
    }
