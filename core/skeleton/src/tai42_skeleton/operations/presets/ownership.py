"""The preset as an owned kind: its record's reach, its owner's writes, the share act and its registration.

A preset's ownership record lives on its versioned document, one record for every version. A
request's create stamps the acting principal as the owner, private; a declared seed is the
platform's own create, owned by the deployment and shared with every principal its role
allows. Every read of one preset is a read act, every write the owner's.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Protocol

from tai42_contract.ownership import EVERYONE, OwnedKindRegistration, OwnershipAct, RecordOutOfReachError
from tai42_contract.presets import PRESET_KIND, PresetOwnership
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_kit.ownership import whole_store_registration

from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app import instance
from tai42_skeleton.operations import BadRequestError, operation
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    created_ownership,
    share_record,
)
from tai42_skeleton.ownership import check_act, owned_create, owners_write, records_in_reach, records_permitting

#: The feature a sharee's role must read to reach a preset shared with it.
PRESET_FEATURE = "presets"


class PresetOwnershipScope(Protocol):
    """How a create decides the new preset's ownership record: entered around the store write."""

    def __call__(self) -> AbstractAsyncContextManager[PresetOwnership]:
        """Open the scope; it yields the new preset's ownership record."""
        ...


@asynccontextmanager
async def requested_preset_ownership() -> AsyncIterator[PresetOwnership]:
    """A request's create: owned by the acting principal, private, under the owner-standing read."""
    async with owned_create(PRESET_KIND) as owner:
        yield PresetOwnership(**created_ownership(owner))


@asynccontextmanager
async def seeded_preset_ownership() -> AsyncIterator[PresetOwnership]:
    """A declared seed's create, the platform's own write: owned by the deployment, shared with everyone."""
    yield PresetOwnership(owner=DEPLOYMENT_PRINCIPAL, visibility="shared", shared_with=EVERYONE, enabled=True)


async def stored_ownership(name: str) -> PresetOwnership:
    """Preset ``name``'s ownership record; a name no preset holds is out of reach."""
    try:
        return await instance.app.presets.store.preset_ownership(name)
    except PresetNotFoundError as exc:
        raise RecordOutOfReachError(PRESET_KIND, name) from exc


async def reached_preset(name: str, act: OwnershipAct) -> PresetOwnership:
    """Preset ``name``'s ownership record once the one check lets the acting principal do ``act`` on it."""
    ownership = await stored_ownership(name)
    await check_act(ownership, act, name=name, feature=PRESET_FEATURE)
    return ownership


async def assert_dispatch_usable(tool_name: str) -> None:
    """A dispatch naming ``tool_name`` is a use of the preset it is or derives from, asked of the one check.

    A dispatch of one of a preset's extension branches is a use of the preset; a name that is
    no preset and no branch of one asks nothing. Raises
    :class:`~tai42_contract.ownership.RecordDisabledError` for a disabled preset and
    :class:`~tai42_contract.ownership.RecordOutOfReachError` for one out of the caller's reach.
    """
    preset = instance.app.preset_manager.preset_origin(tool_name)
    if preset is not None:
        await reached_preset(preset, OwnershipAct.USE)


def preset_owner_write(name: str, act: OwnershipAct) -> AbstractAsyncContextManager[PresetOwnership]:
    """The owner's ``act`` on preset ``name``: its record read, decided and written under the record's lock."""
    return owners_write(PRESET_KIND, name, act, feature=PRESET_FEATURE, read=lambda: stored_ownership(name))


async def presets_in_reach(ownership: Mapping[str, PresetOwnership]) -> set[str]:
    """The names among ``ownership``'s presets the acting principal reads in a list."""
    return {name for name, _ in await records_in_reach(ownership.items(), feature=PRESET_FEATURE)}


def ownership_view(ownership: PresetOwnership) -> dict[str, Any]:
    """The ownership fields a preset row carries."""
    return ownership.model_dump(mode="json")


async def usable_preset_names() -> set[str]:
    """The names of every preset the acting principal may use, as the one check decides a use."""
    return {
        name for name, _ in await records_permitting(await _all_ownership(), OwnershipAct.USE, feature=PRESET_FEATURE)
    }


async def readable_preset_names() -> set[str]:
    """The names of every preset the acting principal reads in a list."""
    return await presets_in_reach(dict(await _all_ownership()))


async def _all_ownership() -> list[tuple[str, PresetOwnership]]:
    return await instance.app.presets.store.list_preset_ownership()


async def _rewrite_ownership(name: str, ownership: PresetOwnership) -> None:
    try:
        await instance.app.presets.store.set_preset_ownership(name, ownership)
    except PresetNotFoundError as exc:
        raise RecordOutOfReachError(PRESET_KIND, name) from exc


def preset_registration() -> OwnedKindRegistration:
    """The preset kind's ownership registration, over the preset store's ownership records."""
    return whole_store_registration(
        PRESET_KIND,
        read_all=_all_ownership,
        rewrite=lambda name, _as_read, ownership: _rewrite_ownership(name, ownership),
    )


async def _share(name: str, share_with: ShareWith | None) -> SharedRecordView:
    async def write(ownership: PresetOwnership) -> None:
        await _rewrite_ownership(name, ownership)

    return await share_record(
        PRESET_KIND, name, share_with, feature=PRESET_FEATURE, read=lambda: stored_ownership(name), write=write
    )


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
    "PRESET_FEATURE",
    "PresetOwnershipScope",
    "assert_dispatch_usable",
    "ownership_view",
    "preset_owner_write",
    "preset_registration",
    "presets_in_reach",
    "reached_preset",
    "requested_preset_ownership",
    "seeded_preset_ownership",
    "share_preset",
    "stored_ownership",
    "unshare_preset",
]
