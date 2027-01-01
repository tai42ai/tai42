"""Which publication's version a request's host names, read from the stores by key."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from tai42_contract.publications import PublicationVersionBody
from tai42_contract.versioning.errors import DocumentNotFoundError

from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.publications.bodies import APP_KIND, read_body
from tai42_skeleton.publications.kinds import PLATFORM_KINDS
from tai42_skeleton.publications.names import can_be_custom_domain
from tai42_skeleton.publications.previews import preview_answers, version_under_test
from tai42_skeleton.publications.publishing_read import PREVIEW_MARK, publishing_configured, publishing_facts
from tai42_skeleton.publications.settings_store import PublicationSettingsRow, publication_settings_store
from tai42_skeleton.publications.store import PublicationRecord, publication_store
from tai42_skeleton.publications.visitor_pages import NOTHING_HERE, NOTHING_PUBLISHED, VisitorCase
from tai42_skeleton.settings.public_base_url import platform_address

#: The operation whose route a deployment serves where it has the publications' routes.
_PUBLISHING_OPERATION: Final = "get_publishing"


@dataclass(frozen=True)
class PublishedVersion:
    """The version a host serves: the publication, enabled, and the version's number and body.

    ``settings`` is the publication's row where finding the version read it, else ``None``.
    """

    record: PublicationRecord
    number: int
    body: PublicationVersionBody
    settings: PublicationSettingsRow | None = None


async def published_at(host: str) -> PublishedVersion | VisitorCase | None:
    """What stands at ``host``, a lower-case host with no port: a version, or the page that says there is none.

    ``None`` is a host of the platform's: its own, one no publication can have, and every host while the
    deployment publishes nothing.
    """
    platform = platform_address()
    if platform is None or host == platform.host or not _publishes():
        return None
    label, _, parent = host.partition(".")
    if label and parent == publishing_facts().domain:
        return await _at_label(label)
    if not can_be_custom_domain(host):
        return None
    record = await publication_store().by_domain(host)
    return None if record is None else _live_version(record)


def _publishes() -> bool:
    return publishing_configured() and route_registry.serves_operation(_PUBLISHING_OPERATION)


async def _at_label(label: str) -> PublishedVersion | VisitorCase:
    name, mark, preview = label.partition(PREVIEW_MARK)
    try:
        record = await publication_store().get(name)
    except DocumentNotFoundError:
        return NOTHING_HERE
    return await _previewed_version(record, preview) if mark else _live_version(record)


def _live_version(record: PublicationRecord) -> PublishedVersion | VisitorCase:
    if not record.ownership.enabled:
        return NOTHING_HERE
    body = record.live.body
    if body.kind in PLATFORM_KINDS and body.files is None:
        return NOTHING_PUBLISHED
    return PublishedVersion(record, record.live.version, body)


async def _previewed_version(record: PublicationRecord, preview: str) -> PublishedVersion | VisitorCase:
    version = await publication_store().version_by_preview(record.document_id, preview)
    if version is None:
        return NOTHING_HERE
    body = read_body(version.body)
    settings, under_test = None, None
    if body.kind == APP_KIND:
        settings = await publication_settings_store().get(record.document_id)
        under_test = await version_under_test(record, settings, read=version)
    if not preview_answers(record, body, under_test=under_test):
        return NOTHING_HERE
    return PublishedVersion(record, version.version, body, settings)


__all__ = ["PublishedVersion", "published_at"]
