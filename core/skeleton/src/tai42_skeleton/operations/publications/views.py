"""A publication and its versions as the doors answer them."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel
from tai42_contract.publications import PublicationSettings, PublicationVersionBody
from tai42_contract.versioning.models import DocumentVersion

from tai42_skeleton.access_control.management import shown_principal_name
from tai42_skeleton.publications.bodies import read_body
from tai42_skeleton.publications.previews import preview_answers, version_under_test
from tai42_skeleton.publications.publishing_read import address_of, preview_address_of
from tai42_skeleton.publications.settings_store import publication_settings_store
from tai42_skeleton.publications.store import PublicationRecord


class PublicationVersionView(BaseModel):
    """One version of a publication.

    ``is_live`` marks the one its address serves, ``is_test`` an app's version under test. ``preview_address``
    is there where ``preview_answers``: where the version's own address serves it.
    """

    version: int
    created_at: str
    body: PublicationVersionBody
    is_live: bool
    is_test: bool
    preview_answers: bool
    preview_address: str | None


class PublishedVersionView(PublicationVersionView):
    """A version as its publish answers it, with the address of its publication."""

    address: str


class LiveVersionView(BaseModel):
    """The version a publication's address serves: its number and its body."""

    version: int
    body: PublicationVersionBody


class PublicationFacts(BaseModel):
    """What every answer of a publication says of it: its name, its kind, whose it is and its address."""

    name: str
    kind: str
    owner: str
    owner_display_name: str
    visibility: Literal["private", "shared"]
    shared_with: list[str] | Literal["*"] | None
    enabled: bool
    address: str


class PublicationView(PublicationFacts):
    """A publication with its live version, an app's version under test and its settings.

    ``runs_as`` is what the tools of its page run as: a key of the owner's, the owner's account, or none.
    """

    live: LiveVersionView
    test: PublicationVersionView | None
    settings: PublicationSettings
    runs_as: str | None


def publication_facts(record: PublicationRecord, owner_name: str) -> dict[str, Any]:
    """The fields of :class:`PublicationFacts` for ``record``, whose owner's display name is ``owner_name``."""
    ownership = record.ownership
    return {
        "name": record.name,
        "kind": record.live.body.kind,
        "owner": ownership.owner,
        "owner_display_name": owner_name,
        "visibility": ownership.visibility,
        "shared_with": ownership.shared_with,
        "enabled": ownership.enabled,
        "address": address_of(record.name),
    }


def _preview_address(
    record: PublicationRecord, body: PublicationVersionBody, under_test: DocumentVersion | None
) -> str | None:
    """The version's preview address, ``None`` where it does not answer."""
    if body.preview is None or not preview_answers(record, body, under_test=under_test):
        return None
    return preview_address_of(record.name, body.preview)


def _version_view(
    record: PublicationRecord, version: DocumentVersion, under_test: DocumentVersion | None
) -> PublicationVersionView:
    body = read_body(version.body)
    preview_address = _preview_address(record, body, under_test)
    return PublicationVersionView(
        version=version.version,
        created_at=version.created_at,
        body=body,
        is_live=version.is_current,
        is_test=under_test is not None and version.version == under_test.version,
        preview_answers=preview_address is not None,
        preview_address=preview_address,
    )


async def version_views(record: PublicationRecord, versions: Sequence[DocumentVersion]) -> list[PublicationVersionView]:
    """``versions`` of the publication ``record``, in their order."""
    row = await publication_settings_store().get(record.document_id)
    under_test = await version_under_test(record, row)
    return [_version_view(record, version, under_test) for version in versions]


async def version_view(record: PublicationRecord, version: DocumentVersion) -> PublicationVersionView:
    """One ``version`` of the publication ``record``."""
    [view] = await version_views(record, [version])
    return view


async def published_version_view(record: PublicationRecord, version: DocumentVersion) -> PublishedVersionView:
    """The ``version`` a publish made of the publication ``record``."""
    view = await version_view(record, version)
    return PublishedVersionView(**dict(view), address=address_of(record.name))


async def publication_view(record: PublicationRecord) -> PublicationView:
    """The publication ``record`` with its settings as they stand."""
    row = await publication_settings_store().get(record.document_id)
    under_test = await version_under_test(record, row)
    return PublicationView(
        **publication_facts(record, await shown_principal_name(record.ownership.owner)),
        live=LiveVersionView(version=record.live.version, body=record.live.body),
        test=None if under_test is None else _version_view(record, under_test, under_test),
        settings=row.settings,
        runs_as=record.ownership.runs_as,
    )


__all__ = [
    "LiveVersionView",
    "PublicationFacts",
    "PublicationVersionView",
    "PublicationView",
    "PublishedVersionView",
    "publication_facts",
    "publication_view",
    "published_version_view",
    "version_view",
    "version_views",
]
