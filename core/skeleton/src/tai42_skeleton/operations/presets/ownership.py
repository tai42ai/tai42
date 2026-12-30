"""The preset as an owned kind: its record's reach, its owner's writes, the share act and its registration.

A preset's ownership record lives on its versioned document, one record for every version. A
request's create stamps the acting principal as the owner, private; a declared seed is the
platform's own create, owned by the deployment and shared with every principal its role
allows. Every read of one preset is a read act, every write the owner's.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from typing import TYPE_CHECKING, Any

from tai42_contract.ownership import (
    EVERYONE,
    OwnedKindRegistration,
    OwnershipAct,
    RecordDisabledError,
    RecordOutOfReachError,
)
from tai42_contract.presets import PRESET_KIND, PresetBody, PresetOwnership
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_contract.versioning.errors import DocumentNotFoundError
from tai42_contract.versioning.models import DocumentRecord
from tai42_kit.ownership import records_to_remove, whole_store_registration

from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app import instance
from tai42_skeleton.operations import BadRequestError, operation
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    share_record,
)
from tai42_skeleton.ownership import (
    check_act,
    check_principal_act,
    owned_create,
    owners_write,
    records_in_reach,
    records_permitting,
    records_permitting_principal,
)
from tai42_skeleton.presets.store import stored_preset_ownership
from tai42_skeleton.tools.binding.errors import UnreachedToolError
from tai42_skeleton.tools.held_names import HeldNames, HoldingRecord, with_origins

if TYPE_CHECKING:
    from tai42_skeleton.operations.reference_check import RegistryReference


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


async def assert_dispatch_usable(tool_name: str) -> None:
    """A dispatch naming ``tool_name`` is a use of the preset it is or derives from, asked of the one check.

    It is asked of the owner of the innermost record in flight that holds the name, of the caller where
    none does. A dispatch of one of a preset's extension branches is a use of the preset; a name that is
    no preset and no branch of one asks nothing. Raises
    :class:`~tai42_skeleton.tools.binding.errors.UnreachedToolError` for a preset that is disabled, out of
    that reach, or bound from another record than the stored one.
    """
    preset = instance.app.preset_manager.preset_origin(tool_name)
    if preset is None:
        return
    owner = await HeldNames.in_flight().owner_holding(tool_name)
    try:
        record = await instance.app.presets.store.get_preset(preset)
        ownership = stored_preset_ownership(record)
        if owner is None:
            await check_act(ownership, OwnershipAct.USE, name=preset)
        else:
            await check_principal_act(owner, ownership, OwnershipAct.USE, name=preset)
    except (PresetNotFoundError, RecordDisabledError, RecordOutOfReachError) as exc:
        raise UnreachedToolError(tool_name) from exc
    if not _bound_from(record):
        raise UnreachedToolError(tool_name)


def _bound_from(record: DocumentRecord) -> bool:
    """Whether the preset bound under ``record``'s name was bound from ``record``, or none is bound under it."""
    presets = instance.app.preset_manager
    return not presets.is_registered(record.name) or presets.bound_record_id(record.name) == record.id


def preset_tools(body: PresetBody, references: Collection[RegistryReference]) -> frozenset[str]:
    """The tool names a preset of ``body`` holds: its base, and the tools among its ``references``."""
    composed = {ref.name for ref in references if ref.registry == "tool"}
    return with_origins({body.base_tool, *composed})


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


def preset_owner_write(name: str, act: OwnershipAct) -> AbstractAsyncContextManager[PresetOwnership]:
    """The owner's ``act`` on preset ``name``: its record read, decided and written under the record's lock."""
    return owners_write(PRESET_KIND, name, act, read=lambda: stored_ownership(name))


async def presets_in_reach(ownership: Mapping[str, PresetOwnership]) -> set[str]:
    """The names among ``ownership``'s presets the acting principal reads in a list."""
    return {name for name, _ in await records_in_reach(ownership.items())}


def ownership_view(ownership: PresetOwnership) -> dict[str, Any]:
    """The ownership fields a preset row carries."""
    return ownership.model_dump(mode="json")


async def usable_preset_names() -> set[str]:
    """The names of every preset the acting principal may use, as :func:`assert_dispatch_usable` decides a use."""
    return (await usable_presets_by({None}))[None]


class PresetUses:
    """Who may use each stored preset, over one store read; a principal's presets are found once."""

    def __init__(self, ownership: Mapping[str, PresetOwnership]) -> None:
        """Over ``ownership``, the record of each preset that may be used, by name."""
        self.ownership = ownership
        self._usable: dict[str | None, set[str]] = {}

    @classmethod
    async def read(cls) -> PresetUses:
        """Over the stored presets, less each this worker binds from another record."""
        records = await instance.app.presets.store.list_presets()
        return cls({record.name: stored_preset_ownership(record) for record in records if _bound_from(record)})

    async def by(self, principal: str | None) -> set[str]:
        """The names of the presets ``principal`` may use, the acting one ``None``."""
        if principal not in self._usable:
            keyed = self.ownership.items()
            if principal is None:
                permitted = await records_permitting(keyed, OwnershipAct.USE)
            else:
                permitted = await records_permitting_principal(principal, keyed, OwnershipAct.USE)
            self._usable[principal] = {name for name, _ in permitted}
        return self._usable[principal]


async def usable_presets_by(principals: Collection[str | None]) -> dict[str | None, set[str]]:
    """The names of the presets each of ``principals`` may use, the acting one ``None``, in one store read."""
    uses = await PresetUses.read()
    return {principal: await uses.by(principal) for principal in principals}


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


async def _remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
    """Delete each preset of ``names`` that is ``owner``'s, whatever still holds it; answer the names gone."""
    # The delete door reads this module.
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
    "PresetUses",
    "assert_dispatch_usable",
    "ownership_view",
    "preset_in_flight",
    "preset_owner_write",
    "preset_registration",
    "preset_tools",
    "presets_in_reach",
    "reached_preset",
    "requested_preset_ownership",
    "seeded_preset_ownership",
    "share_preset",
    "stored_ownership",
    "unshare_preset",
    "usable_preset_names",
    "usable_presets_by",
]
