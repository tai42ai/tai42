"""The publications' reads: the list in the caller's reach, one publication and its versions."""

from __future__ import annotations

from pydantic import BaseModel, RootModel
from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError
from tai42_contract.publications import PUBLICATION_KIND, PublishedFiles
from tai42_contract.versioning.errors import DocumentNotFoundError, DocumentVersionNotFoundError

from tai42_skeleton.access_control.management import principal_display_names
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError
from tai42_skeleton.operations.ownership_acts import USE_ERRORS
from tai42_skeleton.operations.publications.app import live_app_version
from tai42_skeleton.operations.publications.views import (
    PublicationFacts,
    PublicationVersionView,
    PublicationView,
    publication_facts,
    publication_view,
    version_view,
    version_views,
)
from tai42_skeleton.operations.sessions.template_reads import version_number
from tai42_skeleton.ownership.check import records_in_reach
from tai42_skeleton.publications.app_lanes import LaneStateWord, lane_state_word
from tai42_skeleton.publications.bodies import APP_KIND
from tai42_skeleton.publications.previews import may_publish_not_live
from tai42_skeleton.publications.reach import reached_publication
from tai42_skeleton.publications.settings_store import PublicationSettingsRow, publication_settings_store
from tai42_skeleton.publications.store import PublicationRecord, publication_store


class PublicationEntry(PublicationFacts):
    """One publication of the list.

    ``files`` measures its live version's files, none where it has none. ``test_version`` is an app's version
    under test, and ``app_state`` the state of the sandbox its live version runs in, an app's alone.
    """

    domain: str | None
    live_version: int
    files: PublishedFiles | None
    test_version: int | None
    app_state: LaneStateWord | None


class PublicationListView(BaseModel):
    """The publications in the caller's reach."""

    items: list[PublicationEntry]


class PublicationVersionListView(RootModel[list[PublicationVersionView]]):
    """Every version of a publication."""


async def _entry(
    record: PublicationRecord, row: PublicationSettingsRow, *, owner_name: str, publish_not_live: bool
) -> PublicationEntry:
    under_test = await publication_store().test_version(record, row, publish_not_live=publish_not_live)
    app_state = None
    if record.live.body.kind == APP_KIND:
        app_state = await lane_state_word(record.document_id, "live", version=live_app_version(record))
    return PublicationEntry(
        **publication_facts(record, owner_name),
        domain=row.settings.domain,
        live_version=record.live.version,
        files=record.live.body.files,
        test_version=None if under_test is None else under_test.version,
        app_state=app_state,
    )


@operation(
    summary="List the publications",
    tags=["publications"],
    errors=[NotSupportedError],
    response_model=PublicationListView,
)
async def list_publications() -> PublicationListView:
    """List the publications in the caller's reach, in name order, each with its address and its live version."""
    keyed = ((record, record.ownership) for record in await publication_store().list())
    records = [record for record, _ in await records_in_reach(keyed)]
    if not records:
        return PublicationListView(items=[])
    names = await principal_display_names()
    standing = await publication_settings_store().all()
    rows = {record.name: standing.get(record.name, PublicationSettingsRow()) for record in records}
    testers = {record.ownership.owner for record in records if rows[record.name].test_token is not None}
    granted = {owner for owner in testers if await may_publish_not_live(owner)}
    return PublicationListView(
        items=[
            await _entry(
                record,
                rows[record.name],
                owner_name=names.get(record.ownership.owner, record.ownership.owner),
                publish_not_live=record.ownership.owner in granted,
            )
            for record in records
        ]
    )


@operation(
    summary="Get a publication",
    tags=["publications"],
    errors=[NotSupportedError, *USE_ERRORS],
    response_model=PublicationView,
)
async def get_publication(name: str) -> PublicationView:
    """The publication ``name``: its live version, an app's version under test, its settings and its address."""
    return await publication_view(await reached_publication(name, OwnershipAct.READ))


@operation(
    summary="List a publication's versions",
    tags=["publications"],
    errors=[NotSupportedError, *USE_ERRORS],
    response_model=PublicationVersionListView,
)
async def list_publication_versions(name: str) -> list[PublicationVersionView]:
    """Every version of the publication ``name``, oldest first, each with its preview address where that answers."""
    record = await reached_publication(name, OwnershipAct.READ)
    try:
        versions = await publication_store().versions(name)
    except DocumentNotFoundError as exc:
        raise RecordOutOfReachError(PUBLICATION_KIND, name) from exc
    return await version_views(record, versions)


@operation(
    summary="Get a version of a publication",
    tags=["publications"],
    errors=[BadRequestError, NotFoundError, NotSupportedError, *USE_ERRORS],
    response_model=PublicationVersionView,
)
async def get_publication_version(name: str, version: str) -> PublicationVersionView:
    """One version of the publication ``name``, with its preview address where that answers."""
    number = version_number(version)
    record = await reached_publication(name, OwnershipAct.READ)
    try:
        stored = await publication_store().version(name, number)
    except DocumentVersionNotFoundError as exc:
        raise NotFoundError(f"publication {name} has no version {number}") from exc
    return await version_view(record, stored)


__all__ = [
    "PublicationEntry",
    "PublicationListView",
    "PublicationVersionListView",
    "get_publication",
    "get_publication_version",
    "list_publication_versions",
    "list_publications",
]
