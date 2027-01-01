"""Postgres-backed concrete :class:`~tai42_contract.versioning.VersionedStore`.

The generic versioning primitive: append-only version rows over an opaque JSON
``body``, read back as it was written, an active-version pointer, and rollback,
discriminated by ``kind`` and identified by ``(kind, name)``. Two tables (``versioned_documents`` +
``versioned_document_versions``, defined in the skeleton init SQL) hold the state;
Postgres is the sole store — there is no cache layer, because a document's body is
read only at registration/startup and then held in the consumer's closure, not on
a hot per-request path (a consumer that needs a hot read adds its own cache).

The store is body-opaque: it NEVER inspects ``body`` (a typed view owns the shape).
Every write runs inside one ``conn.transaction()`` so a partial failure rolls the
whole write back — no orphan version, no half-bumped pointer. The partial-unique
index ``versioned_documents_active_name_unique`` enforces one ACTIVE row per
``(kind, name)``; a live duplicate surfaces as :class:`DocumentExistsError` —
:meth:`create` ABSORBS the conflict (``ON CONFLICT ... DO NOTHING``, so a losing
concurrent creator never aborts its transaction), while :meth:`rename` maps the
raised violation (an ``UPDATE`` has no ``ON CONFLICT`` clause). The FK
``ON DELETE CASCADE`` drops a document's version rows with its active row on a hard
:meth:`delete`.

Postgres is reached through the app-pooled ``PostgresClient`` so it shares one pool
per DSN with the other durable stores, closed centrally at shutdown.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, LiteralString, cast

from psycopg.errors import UniqueViolation
from tai42_contract.versioning import VersionedStore, VersionedStoreTransaction
from tai42_contract.versioning.errors import (
    DocumentActiveVersionMovedError,
    DocumentExistsError,
    DocumentNotFoundError,
    DocumentVersionNotFoundError,
)
from tai42_contract.versioning.models import ActiveVersion, DocumentRecord, DocumentVersion
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import Json, PostgresClient, read_connection
from tai42_kit.db import component_store_settings

from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.versioning.transaction import PgTransaction, write_cursor

# Name of the partial-unique index enforcing one ACTIVE row per ``(kind, name)``
# (see the skeleton init SQL). A write that trips THIS index hit a live duplicate →
# ``DocumentExistsError``; any other unique violation re-raises.
_ACTIVE_NAME_UNIQUE_INDEX = "versioned_documents_active_name_unique"


def _is_active_name_violation(exc: UniqueViolation) -> bool:
    return getattr(exc.diag, "constraint_name", None) == _ACTIVE_NAME_UNIQUE_INDEX


def _pool() -> AbstractAsyncContextManager[Any]:
    return client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT))


def _refuse_moved(
    kind: str, name: str, checked: ActiveVersion[Any] | None, *, doc_id: int, active_version: int
) -> None:
    """Refuse a write whose caller ``checked`` another version, or another record, than the locked row's."""
    if checked is not None and (checked.record_id, checked.version) != (doc_id, active_version):
        raise DocumentActiveVersionMovedError(kind, name, checked.version)


class PostgresVersionedStore(VersionedStore):
    """Postgres implementation of the generic versioned-document store."""

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[VersionedStoreTransaction]:
        """Open one unit of work over a single pooled connection (BEGIN on entry, COMMIT/ROLLBACK on exit).

        Every write passed the yielded handle as ``tx=`` runs on that one connection, so a role
        change and its audit append commit or roll back together — never a live change without
        its audit.
        """
        async with (
            _pool() as pool,
            pool.connection() as conn,
            conn.transaction(),
        ):
            yield PgTransaction(conn)

    @asynccontextmanager
    async def _read_cursor(self, tx: VersionedStoreTransaction | None) -> AsyncIterator[Any]:
        """Yield a cursor for one read.

        WITHIN a passed ``tx`` it rides that transaction's shared connection, so the read sees
        the transaction's own uncommitted writes and can take a row lock the transaction goes on
        to hold; WITHOUT one it acquires its own pooled connection with no surrounding
        transaction — exactly a stand-alone read.
        """
        if tx is not None:
            async with cast("PgTransaction", tx).conn.cursor() as cur:
                yield cur
            return
        async with (
            _pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            yield cur

    async def create(
        self,
        kind: str,
        name: str,
        body: dict[str, Any],
        tags: list[str] | None = None,
        *,
        tx: VersionedStoreTransaction | None = None,
        ownership: dict[str, Any] | None = None,
    ) -> DocumentRecord:
        """Create a new document at version 1; a live duplicate ``(kind, name)`` raises :class:`DocumentExistsError`."""
        async with write_cursor(tx, _pool) as cur:
            # The claim is CONFLICT-FREE: ``ON CONFLICT ... DO NOTHING`` absorbs the live
            # duplicate, so a LOSING concurrent creator (two replicas seeding the same
            # document as they boot) reads an empty ``RETURNING`` instead of taking a
            # raised unique violation. A raised
            # violation ABORTS the surrounding transaction, so a caller that treats "a
            # sibling already seeded this" as success cannot go on using its unit of work
            # (every later statement fails with ``InFailedSqlTransaction``), and every
            # concurrent boot writes a Postgres ERROR line that reads like corruption.
            # The inference clause repeats the index's columns AND its predicate, so ONLY
            # the live-duplicate conflict is absorbed; any other unique violation raises.
            await cur.execute(
                "INSERT INTO versioned_documents (kind, name, active_version, ownership) VALUES (%s, %s, 1, %s) "
                "ON CONFLICT (kind, name) WHERE is_active DO NOTHING RETURNING id, created_at",
                (kind, name, None if ownership is None else Json(ownership)),
            )
            row = await cur.fetchone()
            if row is None:
                raise DocumentExistsError(kind, name)
            doc_id, created_at = row
            await cur.execute(
                "INSERT INTO versioned_document_versions (document_id, version, body, tags) VALUES (%s, %s, %s, %s)",
                (doc_id, 1, Json(body), tags or []),
            )
            return DocumentRecord(
                id=doc_id,
                kind=kind,
                name=name,
                active_version=1,
                is_active=True,
                created_at=created_at.isoformat(),
                ownership=ownership,
            )

    async def save_version(
        self,
        kind: str,
        name: str,
        body: dict[str, Any],
        tags: list[str] | None = None,
        *,
        tx: VersionedStoreTransaction | None = None,
        checked: ActiveVersion[Any] | None = None,
        make_active: bool = True,
    ) -> DocumentVersion:
        """Append a new version and point active at it; an unknown document raises :class:`DocumentNotFoundError`.

        With ``make_active`` false the active pointer stays where it is.
        Given ``checked``, raises :class:`DocumentActiveVersionMovedError` and writes nothing where that
        record's version is no longer the active one.
        """
        async with write_cursor(tx, _pool) as cur:
            # ``FOR UPDATE`` row-locks the active document so two concurrent
            # saves serialize: the second waits here, then reads the MAX the
            # first already appended and numbers MAX+1 — no duplicate
            # ``(document_id, version)`` insert, no retry loop.
            await cur.execute(
                "SELECT id, active_version FROM versioned_documents "
                "WHERE kind = %s AND name = %s AND is_active FOR UPDATE",
                (kind, name),
            )
            row = await cur.fetchone()
            if row is None:
                raise DocumentNotFoundError(kind, name)
            doc_id, active_version = row
            _refuse_moved(kind, name, checked, doc_id=doc_id, active_version=active_version)
            # ``MAX(version) + 1``, NOT ``active_version + 1``: after a rollback
            # the active pointer trails MAX, so the next version must extend the
            # append log rather than collide with an existing version number.
            await cur.execute(
                "SELECT MAX(version) FROM versioned_document_versions WHERE document_id = %s",
                (doc_id,),
            )
            new_version = _require_row(await cur.fetchone())[0] + 1
            await cur.execute(
                "INSERT INTO versioned_document_versions (document_id, version, body, tags) "
                "VALUES (%s, %s, %s, %s) RETURNING created_at",
                (doc_id, new_version, Json(body), tags or []),
            )
            created_at = _require_row(await cur.fetchone())[0]
            if make_active:
                await cur.execute(
                    "UPDATE versioned_documents SET active_version = %s WHERE id = %s",
                    (new_version, doc_id),
                )
            return DocumentVersion(
                version=new_version,
                body=body,
                tags=list(tags or []),
                created_at=created_at.isoformat(),
                is_current=make_active,
            )

    async def list(self, kind: str) -> list[DocumentRecord]:
        """List every active document of ``kind``, ordered by name."""
        return await self._listed(
            "SELECT id, kind, name, active_version, is_active, created_at, ownership "
            "FROM versioned_documents WHERE kind = %s AND is_active ORDER BY name",
            (kind,),
        )

    async def list_named(self, kind: str, names: Sequence[str]) -> list[DocumentRecord]:
        """The active documents of ``kind`` among ``names``, ordered by name; a name none holds is absent.

        Concrete-only (not on the ``VersionedStore`` protocol).
        """
        return await self._listed(
            "SELECT id, kind, name, active_version, is_active, created_at, ownership "
            "FROM versioned_documents WHERE kind = %s AND name = ANY(%s) AND is_active ORDER BY name",
            (kind, list(names)),
        )

    async def _listed(self, query: LiteralString, params: tuple[object, ...]) -> list[DocumentRecord]:
        """Each document row ``query`` reads, as its record."""
        async with (
            _pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(query, params)
            rows = await cur.fetchall()
        return [
            DocumentRecord(
                id=doc_id,
                kind=row_kind,
                name=row_name,
                active_version=active_version,
                is_active=is_active,
                created_at=created_at.isoformat(),
                ownership=ownership,
            )
            for doc_id, row_kind, row_name, active_version, is_active, created_at, ownership in rows
        ]

    async def list_active_version_and_body(self, kind: str) -> dict[str, ActiveVersion[dict[str, Any]]]:
        """Every active document's active version, its body and its record's identity of ``kind``, keyed by name.

        The batched read that replaces a per-record ``get_active_body`` round-trip: the record, its
        active version pointer and its body are read TOGETHER in one JOIN statement, so a consumer
        that must retain the version beside the body (the preset engine's rehydration)
        can never pair a body with a version from a skewed second read. Concrete-only
        (not on the ``VersionedStore`` protocol).
        """
        async with (
            _pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT d.name, d.id, d.active_version, v.body FROM versioned_documents d "
                "JOIN versioned_document_versions v ON v.document_id = d.id AND v.version = d.active_version "
                "WHERE d.kind = %s AND d.is_active ORDER BY d.name",
                (kind,),
            )
            rows = await cur.fetchall()
        return {
            name: ActiveVersion(record_id=doc_id, version=active_version, body=body)
            for name, doc_id, active_version, body in rows
        }

    async def count_owned(self, kind: str, owners: Sequence[str]) -> int:
        """How many active documents of ``kind`` carry an ownership record whose ``owner`` is one of ``owners``.

        Counted in the database, one row per document whatever its versions. Concrete-only (not on
        the ``VersionedStore`` protocol).
        """
        async with (
            _pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT COUNT(*) FROM versioned_documents "
                "WHERE kind = %s AND is_active AND ownership ->> 'owner' = ANY(%s)",
                (kind, list(owners)),
            )
            return _require_row(await cur.fetchone())[0]

    async def list_every_version_body(self, kind: str) -> dict[str, list[tuple[int, dict[str, Any]]]]:
        """Every version's ``(version, body)`` of every active document of ``kind``, keyed by name.

        One JOIN statement over the whole population, each document's versions oldest first, for a
        reader that must see every version a rollback could re-activate. Concrete-only (not on the
        ``VersionedStore`` protocol).
        """
        async with (
            _pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT d.name, v.version, v.body FROM versioned_documents d "
                "JOIN versioned_document_versions v ON v.document_id = d.id "
                "WHERE d.kind = %s AND d.is_active ORDER BY d.name, v.version",
                (kind,),
            )
            rows = await cur.fetchall()
        versions: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        for name, version, body in rows:
            versions.setdefault(name, []).append((version, body))
        return versions

    async def get_active_version_and_body(self, kind: str, name: str) -> ActiveVersion[dict[str, Any]]:
        """The active version of one document, its body and its record's identity, read TOGETHER in one JOIN.

        The version-aware sibling of :meth:`get_active_body`: the record, its active version and
        its body are captured in a SINGLE statement so they can never disagree
        (the preset engine's edit reload retains the freshly-active version beside the
        body it re-binds). Raises :class:`DocumentNotFoundError` for an unknown
        document, matching :meth:`get_active_body`. Concrete-only (not on the
        ``VersionedStore`` protocol).
        """
        async with (
            _pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT d.id, d.active_version, v.body FROM versioned_documents d "
                "JOIN versioned_document_versions v ON v.document_id = d.id AND v.version = d.active_version "
                "WHERE d.kind = %s AND d.name = %s AND d.is_active",
                (kind, name),
            )
            row = await cur.fetchone()
        if row is None:
            raise DocumentNotFoundError(kind, name)
        doc_id, active_version, body = row
        return ActiveVersion(record_id=doc_id, version=active_version, body=body)

    async def get(self, kind: str, name: str) -> DocumentRecord:
        """Return the active document record for ``(kind, name)``; unknown raises :class:`DocumentNotFoundError`."""
        async with (
            _pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT id, active_version, created_at, ownership FROM versioned_documents "
                "WHERE kind = %s AND name = %s AND is_active",
                (kind, name),
            )
            row = await cur.fetchone()
        if row is None:
            raise DocumentNotFoundError(kind, name)
        doc_id, active_version, created_at, ownership = row
        return DocumentRecord(
            id=doc_id,
            kind=kind,
            name=name,
            active_version=active_version,
            is_active=True,
            created_at=created_at.isoformat(),
            ownership=ownership,
        )

    async def get_active_body(
        self,
        kind: str,
        name: str,
        *,
        tx: VersionedStoreTransaction | None = None,
        for_update: bool = False,
    ) -> dict[str, Any]:
        """Return the active version body for ``(kind, name)``.

        ``for_update`` locks the active row and requires a ``tx``; an unknown document raises
        :class:`DocumentNotFoundError`.
        """
        if for_update and tx is None:
            raise ValueError(
                "get_active_body(for_update=True) requires a tx: a FOR UPDATE lock outside a "
                "transaction is released immediately and locks nothing"
            )
        if for_update:
            return await self._locked_active_body(kind, name, tx)
        async with self._read_cursor(tx) as cur:
            await cur.execute(
                "SELECT v.body FROM versioned_documents d "
                "JOIN versioned_document_versions v ON v.document_id = d.id AND v.version = d.active_version "
                "WHERE d.kind = %s AND d.name = %s AND d.is_active",
                (kind, name),
            )
            row = await cur.fetchone()
        if row is None:
            raise DocumentNotFoundError(kind, name)
        return row[0]

    async def _locked_active_body(self, kind: str, name: str, tx: VersionedStoreTransaction | None) -> dict[str, Any]:
        """Return the active body under a row lock, read in TWO statements — never a JOIN under the lock.

        A single ``JOIN ... FOR UPDATE`` re-scans the versions table under READ COMMITTED
        with an EvalPlanQual hazard: when a second concurrent editor blocks on the lock and
        the first commits (bumping ``active_version``), the blocked scan re-evaluates the
        version join under its ORIGINAL snapshot — where the newly committed version row is
        invisible — so it finds 0 rows and raises a spurious ``DocumentNotFoundError`` for a
        document that plainly exists. Instead: statement (1) locks the parent document row
        ALONE (no join) and yields its ``active_version``; statement (2) is a FRESH read of
        that version's body, issued AFTER the lock, so it sees the committed active version
        (matching ``save_version``'s proven lock-then-read pattern).
        """
        async with self._read_cursor(tx) as cur:
            await cur.execute(
                "SELECT id, active_version FROM versioned_documents "
                "WHERE kind = %s AND name = %s AND is_active FOR UPDATE",
                (kind, name),
            )
            row = await cur.fetchone()
            if row is None:
                raise DocumentNotFoundError(kind, name)
            doc_id, active_version = row
            await cur.execute(
                "SELECT body FROM versioned_document_versions WHERE document_id = %s AND version = %s",
                (doc_id, active_version),
            )
            return _require_row(await cur.fetchone())[0]

    async def list_versions(self, kind: str, name: str) -> list[DocumentVersion]:
        """List every version oldest first, flagging the current one; unknown raises :class:`DocumentNotFoundError`."""
        async with (
            _pool() as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT id, active_version FROM versioned_documents WHERE kind = %s AND name = %s AND is_active",
                (kind, name),
            )
            doc = await cur.fetchone()
            if doc is None:
                raise DocumentNotFoundError(kind, name)
            doc_id, active_version = doc
            await cur.execute(
                "SELECT version, body, tags, created_at FROM versioned_document_versions "
                "WHERE document_id = %s ORDER BY version",
                (doc_id,),
            )
            rows = await cur.fetchall()
        return [
            DocumentVersion(
                version=version,
                body=body,
                tags=list(row_tags or []),
                created_at=created_at.isoformat(),
                is_current=version == active_version,
            )
            for version, body, row_tags, created_at in rows
        ]

    async def get_version(
        self, kind: str, name: str, version: int, *, tx: VersionedStoreTransaction | None = None
    ) -> DocumentVersion:
        """Return one specific ``version`` of a document.

        An unknown document or version raises :class:`DocumentVersionNotFoundError`.
        """
        async with self._read_cursor(tx) as cur:
            await cur.execute(
                "SELECT d.active_version, v.body, v.tags, v.created_at FROM versioned_documents d "
                "JOIN versioned_document_versions v ON v.document_id = d.id "
                "WHERE d.kind = %s AND d.name = %s AND d.is_active AND v.version = %s",
                (kind, name, version),
            )
            row = await cur.fetchone()
        if row is None:
            raise DocumentVersionNotFoundError(kind, name, version)
        active_version, body, row_tags, created_at = row
        return DocumentVersion(
            version=version,
            body=body,
            tags=list(row_tags or []),
            created_at=created_at.isoformat(),
            is_current=version == active_version,
        )

    async def get_deleted_version_body(self, kind: str, name: str, version: int) -> dict[str, Any]:
        """Return the body of ``version`` of the newest soft-deleted document of ``name`` that has it.

        Concrete-only (not on the ``VersionedStore`` protocol). Where none has it,
        :class:`DocumentVersionNotFoundError` is raised; an active document is never read.
        """
        async with self._read_cursor(None) as cur:
            await cur.execute(
                "SELECT v.body FROM versioned_documents d "
                "JOIN versioned_document_versions v ON v.document_id = d.id "
                "WHERE d.kind = %s AND d.name = %s AND NOT d.is_active AND v.version = %s "
                "ORDER BY d.id DESC LIMIT 1",
                (kind, name, version),
            )
            row = await cur.fetchone()
        if row is None:
            raise DocumentVersionNotFoundError(kind, name, version)
        return row[0]

    async def set_version_tags(self, kind: str, name: str, version: int, tags: list[str]) -> None:
        """Replace the ``tags`` annotation on one version row, without touching the body.

        Labels on an immutable version body, edited independently.
        Concrete-only (not on the ``VersionedStore`` protocol). Resolves the active
        document, then UPDATEs the named version's ``tags`` column. Raises
        :class:`DocumentVersionNotFoundError` for an unknown document or version,
        mirroring :meth:`get_version`'s error style.
        """
        async with (
            _pool() as pool,
            pool.connection() as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT id FROM versioned_documents WHERE kind = %s AND name = %s AND is_active",
                (kind, name),
            )
            doc = await cur.fetchone()
            if doc is None:
                raise DocumentVersionNotFoundError(kind, name, version)
            await cur.execute(
                "UPDATE versioned_document_versions SET tags = %s WHERE document_id = %s AND version = %s",
                (list(tags), doc[0], version),
            )
            if cur.rowcount == 0:
                raise DocumentVersionNotFoundError(kind, name, version)

    async def rollback(
        self,
        kind: str,
        name: str,
        version: int,
        *,
        tx: VersionedStoreTransaction | None = None,
        checked: ActiveVersion[Any] | None = None,
    ) -> DocumentRecord:
        """Re-point active to an existing ``version`` with no data copy.

        An unknown document or version raises :class:`DocumentVersionNotFoundError`. Given
        ``checked``, raises :class:`DocumentActiveVersionMovedError` and writes nothing where that
        record's version is no longer the active one.
        """
        async with write_cursor(tx, _pool) as cur:
            # ``FOR UPDATE`` row-locks the active document so a rollback never
            # races a concurrent save's pointer bump — the two serialize on the
            # same row rather than interleaving their ``active_version`` writes.
            await cur.execute(
                "SELECT id, active_version, created_at, ownership FROM versioned_documents "
                "WHERE kind = %s AND name = %s AND is_active FOR UPDATE",
                (kind, name),
            )
            doc = await cur.fetchone()
            if doc is None:
                raise DocumentVersionNotFoundError(kind, name, version)
            doc_id, active_version, created_at, ownership = doc
            _refuse_moved(kind, name, checked, doc_id=doc_id, active_version=active_version)
            await cur.execute(
                "SELECT 1 FROM versioned_document_versions WHERE document_id = %s AND version = %s",
                (doc_id, version),
            )
            if await cur.fetchone() is None:
                raise DocumentVersionNotFoundError(kind, name, version)
            # Re-point the active pointer only — NO data copy.
            await cur.execute(
                "UPDATE versioned_documents SET active_version = %s WHERE id = %s",
                (version, doc_id),
            )
            return DocumentRecord(
                id=doc_id,
                kind=kind,
                name=name,
                active_version=version,
                is_active=True,
                created_at=created_at.isoformat(),
                ownership=ownership,
            )

    async def set_ownership(
        self,
        kind: str,
        name: str,
        ownership: dict[str, Any],
        *,
        tx: VersionedStoreTransaction | None = None,
    ) -> None:
        """Replace the active document's ownership fields; unknown raises :class:`DocumentNotFoundError`."""
        async with write_cursor(tx, _pool) as cur:
            await cur.execute(
                "UPDATE versioned_documents SET ownership = %s WHERE kind = %s AND name = %s AND is_active",
                (Json(ownership), kind, name),
            )
            if cur.rowcount == 0:
                raise DocumentNotFoundError(kind, name)

    async def soft_delete(self, kind: str, name: str, *, tx: VersionedStoreTransaction | None = None) -> None:
        """Mark ``(kind, name)`` inactive, keeping its rows; unknown raises :class:`DocumentNotFoundError`."""
        async with write_cursor(tx, _pool) as cur:
            await cur.execute(
                "UPDATE versioned_documents SET is_active = FALSE WHERE kind = %s AND name = %s AND is_active",
                (kind, name),
            )
            if cur.rowcount == 0:
                raise DocumentNotFoundError(kind, name)

    async def delete(self, kind: str, name: str, *, tx: VersionedStoreTransaction | None = None) -> None:
        """Hard-delete the active document, cascading its version rows.

        An unknown document raises :class:`DocumentNotFoundError`.
        """
        async with write_cursor(tx, _pool) as cur:
            # HARD delete of the ACTIVE row only (structurally at most one per
            # name); the FK cascade drops its version rows with it, while any
            # soft-deleted ghost of the same name is left untouched.
            await cur.execute(
                "DELETE FROM versioned_documents WHERE kind = %s AND name = %s AND is_active",
                (kind, name),
            )
            if cur.rowcount == 0:
                raise DocumentNotFoundError(kind, name)

    async def rename(
        self,
        kind: str,
        name: str,
        new_name: str,
        *,
        tx: VersionedStoreTransaction | None = None,
        checked: ActiveVersion[Any] | None = None,
    ) -> DocumentRecord:
        """Rename the active document to ``new_name``, its record's identity and its full history kept.

        A name clash with a live document raises :class:`DocumentExistsError`. Given ``checked``, raises
        :class:`DocumentActiveVersionMovedError` and writes nothing where that record's version is no
        longer the active one.
        """
        async with write_cursor(tx, _pool) as cur:
            # One UPDATE re-keys the ACTIVE row. The version rows FK on ``document_id``, so the full history,
            # per-version tags, and the ``active_version`` pointer move with the row
            # untouched — nothing is copied. The partial-unique active index makes the
            # collision check-and-claim atomic with the move: a race with a concurrent
            # ``create(new_name)`` resolves to one winner, the loser surfacing as
            # ``DocumentExistsError``. The row the ``UPDATE`` returns is the one it locked and moved;
            # a refusal on it leaves the transaction uncommitted, so the move is not made.
            try:
                await cur.execute(
                    "UPDATE versioned_documents SET name = %s WHERE kind = %s AND name = %s AND is_active "
                    "RETURNING id, active_version, created_at, ownership",
                    (new_name, kind, name),
                )
            except UniqueViolation as exc:
                if _is_active_name_violation(exc):
                    raise DocumentExistsError(kind, new_name) from exc
                raise
            row = await cur.fetchone()
            if row is None:
                raise DocumentNotFoundError(kind, name)
            doc_id, active_version, created_at, ownership = row
            _refuse_moved(kind, name, checked, doc_id=doc_id, active_version=active_version)
            return DocumentRecord(
                id=doc_id,
                kind=kind,
                name=new_name,
                active_version=active_version,
                is_active=True,
                created_at=created_at.isoformat(),
                ownership=ownership,
            )


def _require_row(row: Any) -> Any:
    """Return ``row`` or fail loudly.

    A ``RETURNING``/aggregate read the store just issued must produce a row; a ``None`` here is
    a broken invariant, never a silent default.
    """
    if row is None:
        raise RuntimeError("expected a row from the preceding statement, got none")
    return row
