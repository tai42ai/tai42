"""The publications' settings: a row of ``publication_settings`` while one of its columns is off its default."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Final

from psycopg.errors import UniqueViolation
from tai42_contract.publications import PublicationSettings
from tai42_contract.versioning import VersionedStoreTransaction
from tai42_kit.clients.impl.postgres import read_connection

from tai42_skeleton.db.owned_rows import owned_rows_pool
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.versioning.transaction import write_cursor

_DOMAIN_UNIQUE_CONSTRAINT: Final = "publication_settings_domain_unique"

_SELECT_ROW: Final = (
    "SELECT tools, sandbox_profile, target, domain, test_token FROM publication_settings WHERE document_id = %s"
)
_SELECT_ROWS: Final = (
    "SELECT d.name, s.tools, s.sandbox_profile, s.target, s.domain, s.test_token FROM publication_settings s "
    "JOIN versioned_documents d ON d.id = s.document_id ORDER BY d.name"
)
_LOCK_DOCUMENT: Final = "SELECT 1 FROM versioned_documents WHERE id = %s FOR UPDATE"
_PUT_ROW: Final = (
    "INSERT INTO publication_settings (document_id, tools, sandbox_profile, target, domain, test_token) "
    "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (document_id) DO UPDATE SET tools = EXCLUDED.tools, "
    "sandbox_profile = EXCLUDED.sandbox_profile, target = EXCLUDED.target, domain = EXCLUDED.domain, "
    "test_token = EXCLUDED.test_token"
)
_DELETE_ROW: Final = "DELETE FROM publication_settings WHERE document_id = %s"


@dataclass(frozen=True)
class PublicationSettingsRow:
    """A publication's settings and ``test_token``, the token of an app's version under test; empty, the defaults."""

    settings: PublicationSettings = field(default_factory=PublicationSettings)
    test_token: str | None = None


def _pool() -> AbstractAsyncContextManager[Any]:
    return owned_rows_pool("publication store")


def _row_of(columns: Sequence[Any]) -> PublicationSettingsRow:
    tools, sandbox_profile, target, domain, test_token = columns
    settings = PublicationSettings(tools=tools, sandbox_profile=sandbox_profile, target=target, domain=domain)
    return PublicationSettingsRow(settings, test_token)


class HeldPublicationSettings:
    """A publication's row locked through a ``held`` block, as it stood when locked; its write."""

    def __init__(self, cur: Any, document_id: int, row: PublicationSettingsRow) -> None:
        """Hold ``row`` of the document ``document_id``, written on ``cur``."""
        self._cur = cur
        self._document_id = document_id
        self.row = row

    async def put(self, row: PublicationSettingsRow) -> None:
        """Replace the row with ``row``; one with every column at its default leaves no row.

        A domain another publication holds is a :class:`ConflictError`.
        """
        if row == PublicationSettingsRow():
            await self._cur.execute(_DELETE_ROW, (self._document_id,))
            return
        settings = row.settings
        columns = (settings.tools, settings.sandbox_profile, settings.target, settings.domain, row.test_token)
        try:
            await self._cur.execute(_PUT_ROW, (self._document_id, *columns))
        except UniqueViolation as exc:
            if exc.diag.constraint_name != _DOMAIN_UNIQUE_CONSTRAINT:
                raise
            text = f"{settings.domain} is the custom domain of another publication."
            raise ConflictError(text, extra={"field": "domain"}) from exc


class PublicationSettingsStore:
    """The settings of every publication, keyed by its document's id; one with no row has the defaults."""

    async def get(self, document_id: int) -> PublicationSettingsRow:
        """The settings of the publication ``document_id``."""
        async with _pool() as pool, read_connection(pool) as conn, conn.cursor() as cur:
            await cur.execute(_SELECT_ROW, (document_id,))
            columns = await cur.fetchone()
        return PublicationSettingsRow() if columns is None else _row_of(columns)

    async def all(self) -> dict[str, PublicationSettingsRow]:
        """Every row that stands, keyed by its publication's name, in name order."""
        async with _pool() as pool, read_connection(pool) as conn, conn.cursor() as cur:
            await cur.execute(_SELECT_ROWS)
            return {name: _row_of(columns) for name, *columns in await cur.fetchall()}

    @asynccontextmanager
    async def held(
        self, document_id: int, *, tx: VersionedStoreTransaction | None = None
    ) -> AsyncIterator[HeldPublicationSettings]:
        """Lock the settings of the publication ``document_id`` through the block, in ``tx`` when one is supplied.

        The lock is the document row's, which every write of the publication takes first, so no two of
        them wait on each other. A block that raises lands nothing.
        """
        async with write_cursor(tx, _pool) as cur:
            await cur.execute(_LOCK_DOCUMENT, (document_id,))
            await cur.execute(_SELECT_ROW, (document_id,))
            columns = await cur.fetchone()
            row = PublicationSettingsRow() if columns is None else _row_of(columns)
            yield HeldPublicationSettings(cur, document_id, row)


def publication_settings_store() -> PublicationSettingsStore:
    """The settings' store over the skeleton database."""
    return PublicationSettingsStore()


__all__ = [
    "HeldPublicationSettings",
    "PublicationSettingsRow",
    "PublicationSettingsStore",
    "publication_settings_store",
]
