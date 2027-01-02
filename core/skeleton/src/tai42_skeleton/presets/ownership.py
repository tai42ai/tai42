"""A preset's ownership record: what a create stamps, and who reads and writes the preset.

The record lives on the preset's versioned document, one for every version. A request's create
stamps the acting principal as the owner, private; a declared seed is the platform's own create,
owned by the deployment and shared with every principal its role allows. Every read of one preset
is a read act, every write the owner's.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from tai42_contract.ownership import EVERYONE, OwnershipAct, RecordOutOfReachError
from tai42_contract.presets import PRESET_KIND, PresetOwnership
from tai42_contract.presets.errors import PresetNotFoundError

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app import instance
from tai42_skeleton.ownership.check import check_act, records_in_reach
from tai42_skeleton.ownership.owner_write import owners_write
from tai42_skeleton.ownership.standing import owned_create


@asynccontextmanager
async def requested_preset_ownership() -> AsyncIterator[PresetOwnership]:
    """A request's create: owned by the acting principal, private, under the owner-standing read."""
    async with owned_create(PRESET_KIND) as owner:
        yield PresetOwnership(owner=owner)


@asynccontextmanager
async def seeded_preset_ownership(seed: str) -> AsyncIterator[PresetOwnership]:
    """The create of the declared seed ``seed``, the platform's own write: the deployment's, shared with everyone.

    Its ``seeded_as`` marks the record as the one the seed wrote, while it stands under that name.
    """
    yield PresetOwnership(
        owner=DEPLOYMENT_PRINCIPAL, visibility="shared", shared_with=EVERYONE, enabled=True, seeded_as=seed
    )


async def stored_ownership(name: str) -> PresetOwnership:
    """Preset ``name``'s ownership record; a name no preset holds is out of reach."""
    try:
        return await instance.app.presets.store.preset_ownership(name)
    except PresetNotFoundError as exc:
        raise RecordOutOfReachError(PRESET_KIND, name) from exc


async def reached_preset(name: str, act: OwnershipAct) -> PresetOwnership:
    """Preset ``name``'s ownership record once the one check lets the acting principal do ``act`` on it."""
    ownership = await stored_ownership(name)
    await check_act(ownership, act, name=name)
    return ownership


def preset_owner_write(name: str, act: OwnershipAct) -> AbstractAsyncContextManager[PresetOwnership]:
    """The owner's ``act`` on preset ``name``: its record read, decided and written under the record's lock."""
    return owners_write(PRESET_KIND, name, act, read=lambda: stored_ownership(name))


async def presets_in_reach(ownership: Mapping[str, PresetOwnership]) -> set[str]:
    """The names among ``ownership``'s presets the acting principal reads in a list."""
    return {name for name, _ in await records_in_reach(ownership.items())}


async def readable_preset_names() -> set[str]:
    """The names of every preset the acting principal reads in a list."""
    return await presets_in_reach(dict(await _all_ownership()))


async def _all_ownership() -> list[tuple[str, PresetOwnership]]:
    return await instance.app.presets.store.list_preset_ownership()


__all__ = [
    "preset_owner_write",
    "presets_in_reach",
    "reached_preset",
    "readable_preset_names",
    "requested_preset_ownership",
    "seeded_preset_ownership",
    "stored_ownership",
]
