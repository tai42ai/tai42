"""The delete door: remove a preset (its name IS its live tool) with the branch tools it binds."""

from __future__ import annotations

import logging
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Any

from tai42_contract.errors import OperationError
from tai42_contract.ownership import OwnershipAct
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_contract.versioning import VersionedStoreTransaction
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.app import instance
from tai42_skeleton.app.bus.models import FleetResult
from tai42_skeleton.operations._broadcast import fleet_fanout
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import ConflictError, NotFoundError, OperationFailedError
from tai42_skeleton.operations.holders import delete_holders, removed_by_delete
from tai42_skeleton.operations.live_config import live_judged_config
from tai42_skeleton.operations.ownership_acts import OWNER_ACT_ERRORS
from tai42_skeleton.operations.presets import fanout
from tai42_skeleton.operations.presets.read import require_preset
from tai42_skeleton.operations.response_models.presets import PresetDeleteResult
from tai42_skeleton.ownership.holders import holders_refusal
from tai42_skeleton.presets.ownership import preset_owner_write

logger = logging.getLogger(__name__)


@operation(
    summary="Delete a preset",
    tags=["presets"],
    destructive=True,
    reload_gated=True,
    errors=[ConflictError, NotFoundError, OperationFailedError, *OWNER_ACT_ERRORS],
    response_model=PresetDeleteResult,
)
async def delete_preset(name: str) -> dict[str, Any]:
    """Delete a preset.

    The owner's act. Order: the owner's reach (a ``404`` for a name out of it) → refuse with a
    409 listing every holder of a tool name the delete removes (the preset and its extension
    branch tools) → every delete cascade for each of those names → the removal, the overlay rows
    of those names cleared in its transaction. A cascade that raises fails the delete before anything is removed:
    its typed operation error as it is, any other raise as a ``500`` naming the cascade's
    reason; the cascades already run are not undone. A non-conflicted record is soft-deleted
    and its base + branch tools torn down (one ``list_changed``). A conflicted record whose
    name a live tool holds removes nothing: no holder is asked about, no cascade runs, no
    overlay row changes. Any other conflicted record is held, cascaded and cleared exactly as a
    live preset is. A conflicted record is removed store-side ONLY (HARD delete + drop the
    quarantine entry), touching no registration and firing no emit. Both branches fan the
    removal out on the bus and embed the per-worker fleet report under ``fanout``.
    """
    await require_preset(name, OwnershipAct.DELETE)

    # The one read of the tool names the delete removes; the gate, the cascades and the
    # overlay cleanup all walk it.
    removed = await removed_by_delete(name)
    holders = await delete_holders(removed, await live_judged_config("delete_preset"))
    if holders:
        raise await holders_refusal(f"preset {name!r} cannot be deleted", holders, "remove those references first")
    try:
        report = await _remove(name, removed, preset_owner_write(name, OwnershipAct.DELETE))
    except PresetNotFoundError as exc:
        raise NotFoundError(f"preset {name!r} not found") from exc
    # Embed the per-worker removal fan-out report (mirrors the template writers): a
    # deployer reads it as proof the teardown reached every serving worker.
    return {"name": name, "deleted": True, "fanout": fleet_fanout(report)}


async def remove_preset(name: str) -> None:
    """Remove preset ``name`` as its delete does, whoever holds it, for a caller that locked its record.

    A name no preset is stored under raises :class:`~tai42_contract.presets.errors.PresetNotFoundError`.
    """
    await _remove(name, await removed_by_delete(name), nullcontext())


async def _remove(name: str, removed: list[str], held: AbstractAsyncContextManager[object]) -> FleetResult:
    """Run every delete cascade for each of ``removed``, then remove preset ``name`` under ``held``, fleet-wide."""
    mgr = instance.app.preset_manager
    quarantined = mgr.is_quarantined(name)
    # Cleanup runs before the record is removed; a cascade raising fails the delete with the
    # preset intact, answering the cascade's own typed error as it is and any other raise as a
    # 500 naming the preset, the tool and the reason.
    for cascade in instance.app.tools.delete_cascades():
        for tool_name in removed:
            try:
                await cascade(tool_name)
            except OperationError:
                raise
            except Exception as exc:
                raise OperationFailedError(
                    f"preset {name!r} cannot be deleted — a delete cascade failed for {tool_name!r}: {error_text(exc)}"
                ) from exc

    census = await fanout._census_at_start(fanout._REMOVE_OP)
    if quarantined:
        # A conflicted record was never registered — remove ONLY the stored
        # document (HARD delete, so no ghost/version history lingers), drop the
        # quarantine entry immediately, and touch NO registration (the name may be
        # owned by a foreign tool) and fire NO emit. The removal still fans out so a
        # sibling's in-memory quarantine entry is cleared too. A quarantine entry only
        # ever arises from a store-backed preset, so the hard-delete here always has
        # a store to talk to.
        try:
            async with held, instance.app.versioning.store.transaction() as tx:
                await instance.app.versioning.store.delete("preset", name, tx=tx)
                await clear_overlay_rows(removed, tx)
        except Exception:
            logger.exception("failed to hard-delete conflicted preset record %r", name)
            raise
        mgr.drop_quarantine(name)
        return await fanout._fanout_remove(name, census)

    async with held, instance.app.versioning.store.transaction() as tx:
        await instance.app.presets.store.soft_delete(name, tx=tx)
        await clear_overlay_rows(removed, tx)
    await mgr.remove(name)
    await instance.app.emit_list_changed("tool")
    return await fanout._fanout_remove(name, census)


async def clear_overlay_rows(names: list[str], tx: VersionedStoreTransaction) -> None:
    """Clear the tool_meta overlay row of each tool of ``names`` within ``tx``; a no-op for a name with no row."""
    for tool_name in names:
        await instance.app.tool_meta.store.delete_meta(tool_name, tx=tx)
