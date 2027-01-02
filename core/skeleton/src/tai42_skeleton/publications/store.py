"""The publications' typed view over the versioned-document store (``kind="publication"``).

The active version is the live one. The store's own errors pass through; the operations name them.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any, Final

from psycopg import sql
from psycopg.abc import QueryNoTemplate
from pydantic import ValidationError
from tai42_contract.publications import PublicationOwnership, PublicationSettings, PublicationVersionBody
from tai42_contract.versioning import VersionedStoreTransaction
from tai42_contract.versioning.errors import DocumentNotFoundError
from tai42_contract.versioning.models import ActiveVersion, DocumentRecord, DocumentVersion
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.db.owned_rows import require_owned_rows
from tai42_skeleton.db.reads import skeleton_reading
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.publications.bodies import APP_KIND, read_body, stored_body
from tai42_skeleton.publications.places import store_place
from tai42_skeleton.publications.settings_store import (
    PublicationSettingsRow,
    PublicationSettingsStore,
    publication_settings_store,
)
from tai42_skeleton.versioning.restore_checks import (
    BodyReader,
    RestoreChecker,
    register_body_reader,
    register_restore_check,
)
from tai42_skeleton.versioning.store import PostgresVersionedStore, versioned_store

PUBLICATION_DOCUMENT_KIND: Final = "publication"

_SELECT_RECORDS: Final = sql.SQL(
    "SELECT d.id, d.name, d.ownership, d.active_version, v.body FROM versioned_documents d "
    "JOIN versioned_document_versions v ON v.document_id = d.id AND v.version = d.active_version "
    "WHERE d.kind = %s AND d.is_active "
)
_SELECT_NAMED: Final = _SELECT_RECORDS + sql.SQL("AND d.name = %s")
_SELECT_BY_DOMAIN: Final = _SELECT_RECORDS + sql.SQL(
    "AND d.id = (SELECT document_id FROM publication_settings WHERE domain = %s)"
)
_SELECT_ALL: Final = _SELECT_RECORDS + sql.SQL("ORDER BY d.name")
_SELECT_BY_PREVIEW: Final = (
    "SELECT v.version, v.body, v.tags, v.created_at, v.version = d.active_version FROM versioned_documents d "
    "JOIN versioned_document_versions v ON v.document_id = d.id WHERE d.id = %s AND v.body ->> 'preview' = %s"
)
_COUNT_OF_KIND: Final = (
    "SELECT COUNT(*) FROM versioned_documents d "
    "JOIN versioned_document_versions v ON v.document_id = d.id AND v.version = d.active_version "
    "WHERE d.kind = %s AND d.is_active AND d.ownership ->> 'owner' = ANY(%s) AND v.body ->> 'kind' = %s"
)
_SELECT_OTHER_HOLDER: Final = (
    "SELECT d.name FROM versioned_documents d JOIN versioned_document_versions v ON v.document_id = d.id "
    "WHERE d.kind = %s AND d.is_active AND d.name <> %s AND v.body ->> 'store' = %s LIMIT 1"
)


@dataclass(frozen=True)
class PublicationRecord:
    """A publication as one read found it: its document's id, its name, its ownership and its live version."""

    document_id: int
    name: str
    ownership: PublicationOwnership
    live: ActiveVersion[PublicationVersionBody]


def _ownership_of(name: str, stored: dict[str, Any] | None) -> PublicationOwnership:
    if stored is None:
        raise ValueError(f"stored publication {name!r} carries no ownership record")
    return PublicationOwnership.model_validate(stored)


def _record_of(document: DocumentRecord, body: PublicationVersionBody) -> PublicationRecord:
    live = ActiveVersion(record_id=document.id, version=document.active_version, body=body)
    return PublicationRecord(document.id, document.name, _ownership_of(document.name, document.ownership), live)


async def _rows(query: QueryNoTemplate, params: tuple[object, ...]) -> list[Any]:
    require_owned_rows("publication store")
    async with skeleton_reading(None) as conn, conn.cursor() as cur:
        await cur.execute(query, params)
        return await cur.fetchall()


async def _records(query: QueryNoTemplate, *params: object) -> list[PublicationRecord]:
    return [
        PublicationRecord(
            document_id, name, _ownership_of(name, ownership), ActiveVersion(document_id, version, read_body(body))
        )
        for document_id, name, ownership, version, body in await _rows(query, (PUBLICATION_DOCUMENT_KIND, *params))
    ]


class PublicationStore:
    """The publications over one versioned store and their settings."""

    def __init__(self, spine: PostgresVersionedStore, settings: PublicationSettingsStore) -> None:
        """Wrap the concrete versioned store and the settings' store."""
        self._spine = spine
        self._settings = settings

    def transaction(self) -> AbstractAsyncContextManager[VersionedStoreTransaction]:
        """One transaction the writes given it land in together, the settings' among them."""
        return self._spine.transaction()

    async def create(
        self, name: str, body: PublicationVersionBody, ownership: PublicationOwnership, settings: PublicationSettings
    ) -> PublicationRecord:
        """Make the publication ``name``, ``body`` its version 1 and the live one, with its settings."""
        async with self.transaction() as tx:
            document = await self._spine.create(
                PUBLICATION_DOCUMENT_KIND,
                name,
                stored_body(body),
                tx=tx,
                ownership=ownership.model_dump(mode="json"),
            )
            async with self._settings.held(document.id, tx=tx) as held:
                await held.put(PublicationSettingsRow(settings))
        return _record_of(document, body)

    async def publish(self, name: str, body: PublicationVersionBody, *, live: bool) -> DocumentVersion:
        """Append ``body`` as a version, the live one where ``live``; an app's that is not is its version under test."""
        if live or body.kind != APP_KIND:
            return await self._spine.save_version(PUBLICATION_DOCUMENT_KIND, name, stored_body(body), make_active=live)
        document = await self._spine.get(PUBLICATION_DOCUMENT_KIND, name)
        async with self.transaction() as tx:
            version = await self._spine.save_version(
                PUBLICATION_DOCUMENT_KIND, name, stored_body(body), tx=tx, make_active=False
            )
            async with self._settings.held(document.id, tx=tx) as held:
                await held.put(replace(held.row, test_token=body.preview))
        return version

    async def go_live(self, name: str, version: int) -> PublicationRecord:
        """Make the existing ``version`` the live one, under test no more; no version is written.

        The live version, or one with no files, is a :class:`ConflictError`.
        """
        async with self.transaction() as tx:
            await self._spine.get_active_body(PUBLICATION_DOCUMENT_KIND, name, tx=tx, for_update=True)
            chosen = await self._spine.get_version(PUBLICATION_DOCUMENT_KIND, name, version, tx=tx)
            if chosen.is_current:
                raise ConflictError(f"v{version} is live")
            body = read_body(chosen.body)
            if body.files is None:
                raise ConflictError(f"v{version} has no files")
            document = await self._spine.rollback(PUBLICATION_DOCUMENT_KIND, name, version, tx=tx)
            async with self._settings.held(document.id, tx=tx) as held:
                if held.row.test_token == body.preview:
                    await held.put(replace(held.row, test_token=None))
        return _record_of(document, body)

    async def get(self, name: str) -> PublicationRecord:
        """The publication ``name``."""
        records = await _records(_SELECT_NAMED, name)
        if not records:
            raise DocumentNotFoundError(PUBLICATION_DOCUMENT_KIND, name)
        return records[0]

    async def by_domain(self, domain: str) -> PublicationRecord | None:
        """The publication whose custom domain is ``domain``, lower-cased; ``None`` where none has it."""
        records = await _records(_SELECT_BY_DOMAIN, domain)
        return records[0] if records else None

    async def list(self) -> list[PublicationRecord]:
        """Every publication, in name order."""
        return await _records(_SELECT_ALL)

    async def count(self, owners: Sequence[str], *, kind: str | None = None) -> int:
        """How many publications ``owners`` own, of ``kind`` alone where one is named."""
        if kind is None:
            return await self._spine.count_owned(PUBLICATION_DOCUMENT_KIND, owners)
        [(count,)] = await _rows(_COUNT_OF_KIND, (PUBLICATION_DOCUMENT_KIND, [*owners], kind))
        return count

    async def versions(self, name: str) -> Sequence[DocumentVersion]:
        """Every version of the publication ``name``, oldest first."""
        return await self._spine.list_versions(PUBLICATION_DOCUMENT_KIND, name)

    async def version(self, name: str, version: int) -> DocumentVersion:
        """One version of the publication ``name``."""
        return await self._spine.get_version(PUBLICATION_DOCUMENT_KIND, name, version)

    async def version_by_preview(self, document_id: int, preview: str) -> DocumentVersion | None:
        """The version of the publication ``document_id`` whose token is ``preview``; ``None`` where none has it."""
        for version, body, tags, created_at, is_live in await _rows(_SELECT_BY_PREVIEW, (document_id, preview)):
            return DocumentVersion(
                version=version, body=body, tags=tags, created_at=created_at.isoformat(), is_current=is_live
            )
        return None

    async def test_version(
        self,
        record: PublicationRecord,
        row: PublicationSettingsRow,
        *,
        publish_not_live: bool,
        read: DocumentVersion | None = None,
    ) -> DocumentVersion | None:
        """The version under test of the app ``record``, ``row`` its settings; ``None`` where none is.

        ``publish_not_live`` is whether its owner may publish without going live: without it no version is
        under test. ``read`` is a version of ``record`` already read; where it is the one under test, no other
        is read. A token no version carries raises ``RuntimeError``.
        """
        if row.test_token is None or not publish_not_live:
            return None
        if read is not None and read_body(read.body).preview == row.test_token:
            return read
        version = await self.version_by_preview(record.document_id, row.test_token)
        if version is None:
            raise RuntimeError(f"no version of publication {record.name!r} carries its test token {row.test_token!r}")
        return version

    async def set_ownership(
        self, name: str, ownership: PublicationOwnership, *, tx: VersionedStoreTransaction | None = None
    ) -> None:
        """Replace the ownership record of the publication ``name``, in ``tx`` when one is supplied."""
        await self._spine.set_ownership(PUBLICATION_DOCUMENT_KIND, name, ownership.model_dump(mode="json"), tx=tx)

    async def rename(self, name: str, new_name: str) -> None:
        """Re-key the publication ``name`` to ``new_name``; its id, versions and settings stay its own."""
        await self._spine.rename(PUBLICATION_DOCUMENT_KIND, name, new_name)

    async def delete(self, name: str) -> None:
        """Delete the publication ``name``: its versions, its settings and its app's rows go with it."""
        await self._spine.delete(PUBLICATION_DOCUMENT_KIND, name)


def publication_store() -> PublicationStore:
    """The publications' view over the active versioned-document store."""
    return PublicationStore(versioned_store(), publication_settings_store())


async def _check_restored(record: DocumentRecord, body: dict[str, Any]) -> None:
    """Refuse a document whose ownership record does not read, or whose files' place another publication holds.

    A record that does not read is refused naming each refusal and quoting no value. A publication renamed since
    the backup holds the place its older record names: the two would serve the same files, and the end of one
    would remove the other's.
    """
    try:
        _ownership_of(record.name, record.ownership)
    except ValidationError as exc:
        raise ValueError(refusals_text(PublicationOwnership, exc)) from exc
    store = read_body(body).store
    for (holder,) in await _rows(_SELECT_OTHER_HOLDER, (PUBLICATION_DOCUMENT_KIND, record.name, store)):
        raise ValueError(f"its files' place {store_place(store)}/ belongs to publication '{holder}'")


@asynccontextmanager
async def _open_restore_check() -> AsyncIterator[RestoreChecker]:
    yield _check_restored


register_body_reader(PUBLICATION_DOCUMENT_KIND, BodyReader(PublicationVersionBody, read_body))
register_restore_check(PUBLICATION_DOCUMENT_KIND, _open_restore_check)


__all__ = [
    "PUBLICATION_DOCUMENT_KIND",
    "PublicationRecord",
    "PublicationStore",
    "publication_store",
]
