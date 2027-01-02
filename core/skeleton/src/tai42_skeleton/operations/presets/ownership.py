"""The preset as an owned kind: the tools one in flight holds, the share act and the kind's registration."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import suppress

from tai42_contract.ownership import OwnedKindRegistration, RecordOutOfReachError
from tai42_contract.presets import PRESET_KIND, PresetOwnership
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_contract.versioning.errors import DocumentNotFoundError
from tai42_kit.ownership import records_to_remove, whole_store_registration

from tai42_skeleton.app import instance
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    share_record,
)
from tai42_skeleton.presets.held_tools import preset_tools
from tai42_skeleton.presets.ownership import _all_ownership, stored_ownership
from tai42_skeleton.presets.store import stored_preset_ownership
from tai42_skeleton.presets.usable import _bound_from
from tai42_skeleton.tools.held_names import HoldingRecord


async def preset_in_flight(name: str) -> HoldingRecord | None:
    """The tool names preset ``name`` holds, its base and those its body composes; ``None`` where it is gone."""
    from tai42_skeleton.operations.reference_graph import stored_body_references

    store, presets = instance.app.presets.store, instance.app.preset_manager
    try:
        record = await store.get_preset(name)
        bound = presets.is_registered(name) and _bound_from(record)
        current = bound and presets.active_version(name) == record.active_version
        body = presets.get_spec(name) if current else await store.get_active_body(name)
    except PresetNotFoundError:
        return None
    tools = preset_tools(body, await stored_body_references(name, body))
    return HoldingRecord(stored_preset_ownership(record), tools)


async def _rewrite_ownership(name: str, ownership: PresetOwnership) -> None:
    try:
        await instance.app.presets.store.set_preset_ownership(name, ownership)
    except PresetNotFoundError as exc:
        raise RecordOutOfReachError(PRESET_KIND, name) from exc


async def _remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
    """Delete each preset of ``names`` that is ``owner``'s, whatever still holds it; answer the names gone."""
    from tai42_skeleton.operations.presets.delete import remove_preset

    leaving = records_to_remove(owner, names, await _all_ownership())
    for name, ownership in leaving.items():
        if ownership is not None:
            # One deleted since the read is gone, as the removal leaves it.
            with suppress(PresetNotFoundError, DocumentNotFoundError):
                await remove_preset(name)
    return list(leaving)


def preset_registration() -> OwnedKindRegistration:
    """The preset kind's ownership registration, over the preset store's ownership records."""
    return whole_store_registration(
        PRESET_KIND,
        read_all=_all_ownership,
        rewrite=lambda name, _as_read, ownership: _rewrite_ownership(name, ownership),
        remove_with_owner=_remove_with_owner,
        share_route="/api/presets/{name}/share",
    )


async def _share(name: str, share_with: ShareWith | None) -> SharedRecordView:
    async def write(ownership: PresetOwnership) -> None:
        await _rewrite_ownership(name, ownership)

    return await share_record(PRESET_KIND, name, share_with, read=lambda: stored_ownership(name), write=write)


@operation(
    summary="Share a preset",
    tags=["presets"],
    errors=[BadRequestError, *OWNER_ACT_ERRORS],
    request_model=ShareRequest,
    response_model=SharedRecordView,
)
async def share_preset(name: str, share_with: ShareWith) -> SharedRecordView:
    """Share the preset ``name`` — every version — with the principals named, or with ``*``, its owner's act."""
    return await _share(name, share_with)


@operation(
    summary="Unshare a preset",
    tags=["presets"],
    errors=[*OWNER_ACT_ERRORS],
    response_model=SharedRecordView,
)
async def unshare_preset(name: str) -> SharedRecordView:
    """Return the preset ``name`` to private, its owner's act."""
    return await _share(name, None)


__all__ = [
    "preset_in_flight",
    "preset_registration",
    "share_preset",
    "unshare_preset",
]
