"""The publication as an owned kind: its owner's writes, its registration, its end and the counts of a person's limits.

A publication's ownership record lives on its versioned document, one record for every version.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress

from tai42_contract.app import tai42_app
from tai42_contract.ownership import OwnedKindRegistration, OwnershipAct, RecordOutOfReachError
from tai42_contract.publications import PUBLICATION_KIND, PublicationOwnership
from tai42_contract.versioning.errors import DocumentNotFoundError
from tai42_kit.db import component_store_configured
from tai42_kit.ownership import records_to_remove, whole_store_registration

from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.limits.usage import register_usage_count
from tai42_skeleton.ownership.owner_write import owners_write
from tai42_skeleton.publications.app_lanes import destroy_app, sleep_app
from tai42_skeleton.publications.app_rows import Lane, LaneHold, LaneHoldLostError, app_rows
from tai42_skeleton.publications.bodies import APP_KIND, read_body
from tai42_skeleton.publications.places import store_place
from tai42_skeleton.publications.reach import stored_publication
from tai42_skeleton.publications.store import PublicationRecord, publication_store


async def stored_publication_ownership(name: str) -> PublicationOwnership:
    """The ownership record of the publication ``name``; a name no publication holds is out of reach."""
    return (await stored_publication(name)).ownership


def publication_owner_write(name: str, act: OwnershipAct) -> AbstractAsyncContextManager[PublicationOwnership]:
    """The owner's ``act`` on the publication ``name``: its record read, decided and written under the record's lock."""
    return owners_write(PUBLICATION_KIND, name, act, read=lambda: stored_publication_ownership(name))


async def count_owned_publications(principal_ids: Sequence[str]) -> int:
    """How many publications ``principal_ids`` own, of every kind; none where no skeleton database is configured."""
    return await _count(principal_ids, kind=None)


async def count_owned_apps(principal_ids: Sequence[str]) -> int:
    """How many apps ``principal_ids`` own; none where no skeleton database is configured."""
    return await _count(principal_ids, kind=APP_KIND)


async def _count(principal_ids: Sequence[str], *, kind: str | None) -> int:
    if not component_store_configured(SKELETON_COMPONENT):
        return 0
    return await publication_store().count(principal_ids, kind=kind)


register_usage_count("max_publications", count_owned_publications)
register_usage_count("max_apps", count_owned_apps)


async def rewrite_publication_ownership(name: str, ownership: PublicationOwnership) -> None:
    """Store the ownership record of the publication ``name``; one that no longer stands is out of reach."""
    try:
        await publication_store().set_ownership(name, ownership)
    except DocumentNotFoundError as exc:
        raise RecordOutOfReachError(PUBLICATION_KIND, name) from exc


async def _rewrite(name: str, as_read: PublicationOwnership, ownership: PublicationOwnership) -> None:
    await rewrite_publication_ownership(name, ownership)
    if as_read.enabled and not ownership.enabled:
        await _sleep_if_app(name)


async def _sleep_if_app(name: str) -> None:
    record = await publication_store().get(name)
    if record.live.body.kind == APP_KIND:
        await sleep_app(record.document_id)


async def remove_publication(name: str) -> None:
    """Remove the publication ``name``: an app's sandboxes with their disks, its files in storage, then its record.

    The record goes last, so a removal cut short is run again from it. An app one of whose sandboxes is being
    brought up is a :class:`ConflictError`, and nothing of it is removed.
    """
    record = await publication_store().get(name)
    if record.live.body.kind == APP_KIND:
        await _remove_app(record)
        return
    await _remove_files(name)
    await publication_store().delete(name)


async def _remove_app(record: PublicationRecord) -> None:
    """Remove an app under the holds of its lanes, so that no visitor's request brings a sandbox up meanwhile.

    The holds go with the record.
    """
    async with _lane_held(record, "live") as live, _lane_held(record, "test") as test:
        async with live.kept(), test.kept():
            await destroy_app(record.document_id)
            await _remove_files(record.name)
        await publication_store().delete(record.name)


@asynccontextmanager
async def _lane_held(record: PublicationRecord, lane: Lane) -> AsyncIterator[LaneHold]:
    """Hold a lane of an app, let go again where the work under the hold fails; one held already is refused."""
    hold = await app_rows().take_hold(record.document_id, lane)
    if hold is None:
        raise ConflictError(f"the {lane} app of publication '{record.name}' is being brought up for a visitor")
    try:
        yield hold
    except BaseException:
        with suppress(LaneHoldLostError):
            await hold.let_go()
        raise


async def _remove_files(name: str) -> None:
    """Delete every object under the places the publication's versions name.

    With no storage provider a publication none of whose versions has files has nothing to delete.
    """
    bodies = [read_body(version.body) for version in await publication_store().versions(name)]
    manager = tai42_app.storage.resource_manager
    if not manager.has_provider and all(body.files is None for body in bodies):
        return
    for store in sorted({body.store for body in bodies}):
        await manager.remove_objects_unasked(await manager.provider.list(store_place(store)))


async def _all_ownership() -> list[tuple[str, PublicationOwnership]]:
    return [(record.name, record.ownership) for record in await publication_store().list()]


async def _remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
    """Remove each publication of ``names`` that is ``owner``'s; answer the names gone."""
    leaving = records_to_remove(owner, names, await _all_ownership())
    for name, ownership in leaving.items():
        if ownership is not None:
            # One deleted since the read is gone, as the removal leaves it.
            with suppress(DocumentNotFoundError, RecordOutOfReachError):
                await remove_publication(name)
    return list(leaving)


def publication_registration() -> OwnedKindRegistration:
    """The publication kind's registration with the ownership registry; a disable sleeps an app's sandboxes."""
    return whole_store_registration(
        PUBLICATION_KIND,
        read_all=_all_ownership,
        rewrite=_rewrite,
        remove_with_owner=_remove_with_owner,
        share_route="/api/publications/{name}/share",
    )


__all__ = [
    "count_owned_apps",
    "count_owned_publications",
    "publication_owner_write",
    "publication_registration",
    "remove_publication",
    "rewrite_publication_ownership",
    "stored_publication_ownership",
]
