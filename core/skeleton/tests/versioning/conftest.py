"""A stateful fake Postgres for the generic versioned-document store tests.

Mirrors the repo's pg-backed store test pattern (``connectors/store`` fakes): a
stand-in that models the two tables in memory and interprets the store's SQL by
normalized prefix, monkeypatched in over the pooled ``client_ctx``. It is faithful
to the real Postgres semantics the store leans on:

* ``transaction()`` snapshots the tables on enter and RESTORES them on an
  exception (a real rollback), so a partial-failure write leaves no orphan;
* a statement that RAISES inside a transaction ABORTS it, exactly as Postgres does:
  every later statement on that connection fails with ``InFailedSqlTransaction``
  until the block ends. Without this, a fake would silently accept work a real
  database refuses and hide a poisoned-transaction defect;
* the partial-unique index ``versioned_documents_active_name_unique`` is enforced
  — a second ACTIVE row for a ``(kind, name)`` is refused. A plain insert raises a
  ``UniqueViolation`` carrying the index name (as psycopg reports it); an insert
  carrying the store's ``ON CONFLICT ... DO NOTHING`` inference instead writes
  nothing and returns no row;
* the FK ``ON DELETE CASCADE`` removes a document's version rows with its row.

Served beside the tool-metadata fake (``tool_meta``), the two are one database, as the stores
have it: a statement over the overlay's tables made on this fake's connection runs there, in the
same transaction.

An injectable ``fault`` forces a chosen statement to raise, driving the
partial-failure rollback paths.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg.errors import InFailedSqlTransaction, UniqueViolation
from tai42_kit.clients.impl.postgres import Json

import tai42_skeleton.versioning.store as store_module

from .._fakes.client_ctx import serve_fake_postgres
from ..tool_meta.conftest import FakeToolMetaPg
from ._backup_pg import FakeVersioningBackupPg, serve_fake_versioning_backup_pg

_ACTIVE_NAME_UNIQUE_INDEX = "versioned_documents_active_name_unique"
_BASE_TIME = datetime(2024, 1, 1, tzinfo=UTC)


_DOC_VERSION_UNIQUE_CONSTRAINT = "versioned_document_versions_doc_version_unique"


class _ActiveNameViolation(UniqueViolation):
    """A UniqueViolation carrying the partial-unique index name, as psycopg reports
    a duplicate active ``(kind, name)``."""

    diag: Any = SimpleNamespace(constraint_name=_ACTIVE_NAME_UNIQUE_INDEX)


class _DocVersionViolation(UniqueViolation):
    """A UniqueViolation carrying the ``(document_id, version)`` unique-constraint
    name, as psycopg reports a duplicate append. The store never maps this one — a
    numbering regression surfaces as a raw violation here, exactly as real Postgres
    would raise it, so the fake cannot silently accept a colliding version."""

    diag: Any = SimpleNamespace(constraint_name=_DOC_VERSION_UNIQUE_CONSTRAINT)


def _unwrap(value: Any) -> Any:
    return value.obj if isinstance(value, Json) else value


class _FakeTxn:
    """Snapshot-and-restore savepoint: rolls the tables back on any exception, and
    marks the connection's transaction block open/closed so an erroring statement
    inside it aborts the block (and a clean exit clears the abort)."""

    def __init__(self, pg: FakeVersioningPg, conn: _FakeConn) -> None:
        self._pg = pg
        self._conn = conn
        self._snapshot: tuple[list[dict], list[dict]] | None = None
        self._tool_meta_txn: Any = None

    async def __aenter__(self) -> _FakeTxn:
        self._snapshot = (copy.deepcopy(self._pg.documents), copy.deepcopy(self._pg.versions))
        self._conn.in_transaction = True
        if self._conn.tool_meta is not None:
            self._tool_meta_txn = self._conn.tool_meta.transaction()
            await self._tool_meta_txn.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None and self._snapshot is not None:
            self._pg.documents, self._pg.versions = self._snapshot
        self._conn.in_transaction = False
        self._conn.aborted = False
        if self._tool_meta_txn is not None:
            await self._tool_meta_txn.__aexit__(exc_type, exc, tb)
        return False


class _FakeCursor:
    def __init__(self, pg: FakeVersioningPg, conn: _FakeConn) -> None:
        self._pg = pg
        self._conn = conn
        self.rowcount = 0
        self._one: Any = None
        self._all: list = []

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def execute(self, sql: str, params: tuple = ()) -> None:
        # A transaction block that already took a statement error refuses everything
        # until it ends — the real Postgres rule the store's writes are shaped around.
        if self._conn.aborted:
            raise InFailedSqlTransaction("current transaction is aborted, commands ignored until end of transaction")
        try:
            await self._execute(sql, params)
        except Exception:
            if self._conn.in_transaction:
                self._conn.aborted = True
            raise

    async def _execute(self, sql: str, params: tuple = ()) -> None:
        norm = " ".join(sql.split())
        pg = self._pg
        pg.executed.append(norm)
        if pg.fault is not None and norm.startswith(pg.fault[0]):
            raise pg.fault[1]
        self._one = None
        self._all = []
        self.rowcount = 0

        if self._conn.tool_meta is not None and ("tool_meta" in norm or "tool_folders" in norm):
            async with self._conn.tool_meta.cursor() as overlay:
                await overlay.execute(sql, params)
                self._one, self._all = await overlay.fetchone(), await overlay.fetchall()
        elif norm.startswith("INSERT INTO versioned_documents"):
            kind, name, ownership = params
            if any(d["kind"] == kind and d["name"] == name and d["is_active"] for d in pg.documents):
                # ``ON CONFLICT ... DO NOTHING`` absorbs the live duplicate (nothing
                # written, empty RETURNING); a plain insert trips the index.
                # The fake pins the EXACT arbiter the migration's partial index
                # supports; any drift (columns, predicate, action) must fail
                # offline the way Postgres would reject or mis-absorb it.
                if "ON CONFLICT (kind, name) WHERE is_active DO NOTHING" not in norm:
                    raise _ActiveNameViolation()
                return
            doc = {
                "id": pg.next_doc_id(),
                "kind": kind,
                "name": name,
                "active_version": 1,
                "is_active": True,
                "created_at": pg.next_time(),
                "ownership": _unwrap(ownership),
            }
            pg.documents.append(doc)
            self._one = (doc["id"], doc["created_at"])
        elif norm.startswith("INSERT INTO versioned_document_versions"):
            doc_id, version, body, tags = params
            if any(v["document_id"] == doc_id and v["version"] == version for v in pg.versions):
                raise _DocVersionViolation()
            pg.versions.append(
                {
                    "id": pg.next_ver_id(),
                    "document_id": doc_id,
                    "version": version,
                    "body": _unwrap(body),
                    "tags": list(tags),
                    "created_at": pg.next_time(),
                }
            )
            if "RETURNING created_at" in norm:
                self._one = (pg.versions[-1]["created_at"],)
        elif norm.startswith("SELECT MAX(version)"):
            (doc_id,) = params
            versions = [v["version"] for v in pg.versions if v["document_id"] == doc_id]
            self._one = (max(versions) if versions else None,)
        elif norm.startswith("UPDATE versioned_documents SET active_version"):
            active_version, doc_id = params
            for d in pg.documents:
                if d["id"] == doc_id:
                    d["active_version"] = active_version
        elif norm.startswith("UPDATE versioned_documents SET name"):
            new_name, kind, name = params
            # Mirror real Postgres: a missing source row updates zero rows (no
            # index evaluation), and the partial-unique active index on
            # (kind, new_name) never conflicts with the row being updated.
            doc = pg.active_doc(kind, name)
            if doc is not None:
                if any(
                    d["kind"] == kind and d["name"] == new_name and d["is_active"] and d is not doc
                    for d in pg.documents
                ):
                    raise _ActiveNameViolation()
                doc["name"] = new_name
                self.rowcount = 1
                if "RETURNING id, active_version, created_at, ownership" in norm:
                    self._one = (doc["id"], doc["active_version"], doc["created_at"], doc["ownership"])
        elif norm.startswith("UPDATE versioned_documents SET ownership"):
            ownership, kind, name = params
            doc = pg.active_doc(kind, name)
            if doc is not None:
                doc["ownership"] = _unwrap(ownership)
                self.rowcount = 1
        elif norm.startswith("UPDATE versioned_document_versions SET tags"):
            tags, doc_id, version = params
            ver = pg.version_row(doc_id, version)
            if ver is not None:
                ver["tags"] = list(tags)
                self.rowcount = 1
        elif norm.startswith("UPDATE versioned_documents SET is_active = FALSE"):
            kind, name = params
            for d in pg.documents:
                if d["kind"] == kind and d["name"] == name and d["is_active"]:
                    d["is_active"] = False
                    self.rowcount = 1
        elif norm.startswith("DELETE FROM versioned_documents"):
            kind, name = params
            doc = next((d for d in pg.documents if d["kind"] == kind and d["name"] == name and d["is_active"]), None)
            if doc is not None:
                pg.documents = [d for d in pg.documents if d["id"] != doc["id"]]
                pg.versions = [v for v in pg.versions if v["document_id"] != doc["id"]]  # FK cascade
                self.rowcount = 1
        elif norm.startswith("SELECT id, active_version FROM versioned_documents"):
            self._one = self._active_doc_tuple(params, ("id", "active_version"))
        elif norm.startswith("SELECT id FROM versioned_documents"):
            self._one = self._active_doc_tuple(params, ("id",))
        elif norm.startswith("SELECT id, active_version, created_at, ownership FROM versioned_documents"):
            self._one = self._active_doc_tuple(params, ("id", "active_version", "created_at", "ownership"))
        elif norm.startswith(
            "SELECT id, kind, name, active_version, is_active, created_at, ownership FROM versioned_documents"
        ):
            kind, *named = params
            assert bool(named) == ("AND name = ANY(%s)" in norm)
            self._all = [
                (d["id"], d["kind"], d["name"], d["active_version"], d["is_active"], d["created_at"], d["ownership"])
                for d in sorted(pg.documents, key=lambda d: d["name"])
                if d["kind"] == kind and d["is_active"] and all(d["name"] in names for names in named)
            ]
        elif norm.startswith("SELECT d.name, d.id, d.active_version, v.body FROM versioned_documents d"):
            (kind,) = params
            versioned_rows: list[tuple[str, int, int, Any]] = []
            for doc in sorted(pg.documents, key=lambda d: d["name"]):
                if doc["kind"] != kind or not doc["is_active"]:
                    continue
                ver = pg.version_row(doc["id"], doc["active_version"])
                if ver is not None:
                    versioned_rows.append((doc["name"], doc["id"], doc["active_version"], ver["body"]))
            self._all = versioned_rows
        elif norm.startswith("SELECT COUNT(*) FROM versioned_documents WHERE kind = %s AND is_active AND ownership"):
            kind, owners = params
            self._one = (
                sum(
                    1
                    for d in pg.documents
                    if d["kind"] == kind and d["is_active"] and (d["ownership"] or {}).get("owner") in owners
                ),
            )
        elif norm.startswith("SELECT d.name, v.version, v.body FROM versioned_documents d"):
            (kind,) = params
            version_rows: list[tuple[str, int, Any]] = []
            for doc in sorted(pg.documents, key=lambda d: d["name"]):
                if doc["kind"] != kind or not doc["is_active"]:
                    continue
                version_rows.extend(
                    (doc["name"], v["version"], v["body"])
                    for v in sorted(pg.versions, key=lambda v: v["version"])
                    if v["document_id"] == doc["id"]
                )
            self._all = version_rows
        elif norm.startswith("SELECT d.name, v.body FROM versioned_documents d"):
            (kind,) = params
            rows: list[tuple[str, Any]] = []
            for doc in sorted(pg.documents, key=lambda d: d["name"]):
                if doc["kind"] != kind or not doc["is_active"]:
                    continue
                ver = pg.version_row(doc["id"], doc["active_version"])
                if ver is not None:
                    rows.append((doc["name"], ver["body"]))
            self._all = rows
        elif norm.startswith("SELECT d.id, d.active_version, v.body FROM versioned_documents d"):
            kind, name = params
            doc = pg.active_doc(kind, name)
            if doc is not None:
                ver = pg.version_row(doc["id"], doc["active_version"])
                if ver is not None:
                    self._one = (doc["id"], doc["active_version"], ver["body"])
        elif norm.startswith("SELECT v.body FROM versioned_documents d") and "NOT d.is_active" in norm:
            kind, name, version = params
            deleted = [
                ver["body"]
                for d in pg.documents
                if (d["kind"], d["name"], d["is_active"]) == (kind, name, False)
                and (ver := pg.version_row(d["id"], version)) is not None
            ]
            self._one = (deleted[-1],) if deleted else None
        elif norm.startswith("SELECT v.body FROM versioned_documents d"):
            kind, name = params
            doc = pg.active_doc(kind, name)
            if doc is not None:
                ver = pg.version_row(doc["id"], doc["active_version"])
                if ver is not None:
                    self._one = (ver["body"],)
        elif norm.startswith("SELECT body FROM versioned_document_versions"):
            doc_id, version = params
            ver = pg.version_row(doc_id, version)
            self._one = None if ver is None else (ver["body"],)
        elif norm.startswith("SELECT version, body, tags, created_at FROM versioned_document_versions"):
            (doc_id,) = params
            self._all = [
                (v["version"], v["body"], list(v["tags"]), v["created_at"])
                for v in sorted(pg.versions, key=lambda v: v["version"])
                if v["document_id"] == doc_id
            ]
        elif norm.startswith("SELECT d.active_version, v.body, v.tags, v.created_at FROM versioned_documents d"):
            kind, name, version = params
            doc = pg.active_doc(kind, name)
            if doc is not None:
                ver = pg.version_row(doc["id"], version)
                if ver is not None:
                    self._one = (doc["active_version"], ver["body"], list(ver["tags"]), ver["created_at"])
        elif norm.startswith("SELECT 1 FROM versioned_document_versions"):
            doc_id, version = params
            self._one = (1,) if pg.version_row(doc_id, version) is not None else None
        else:
            raise AssertionError(f"unhandled SQL in fake: {norm!r}")

    def _active_doc_tuple(self, params: tuple, cols: tuple[str, ...]) -> tuple | None:
        kind, name = params
        doc = self._pg.active_doc(kind, name)
        return None if doc is None else tuple(doc[c] for c in cols)

    async def fetchone(self) -> Any:
        return self._one

    async def fetchall(self) -> list:
        return self._all


class _FakeConn:
    def __init__(self, pg: FakeVersioningPg) -> None:
        self._pg = pg
        # Transaction-block state, shared by every cursor opened on this connection:
        # ``aborted`` is set by an erroring statement inside an open block.
        self.in_transaction = False
        self.aborted = False
        self.tool_meta = None if pg.tool_meta is None else pg.tool_meta.new_connection()

    async def __aenter__(self) -> _FakeConn:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    autocommit = False

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._pg, self)

    def transaction(self) -> _FakeTxn:
        return _FakeTxn(self._pg, self)


class FakeVersioningPg:
    """In-memory stand-in for the two versioned-document tables."""

    def __init__(self) -> None:
        self.documents: list[dict] = []
        self.versions: list[dict] = []
        self.executed: list[str] = []
        self.fault: tuple[str, Exception] | None = None
        self.tool_meta: FakeToolMetaPg | None = None
        self._doc_seq = 0
        self._ver_seq = 0
        self._time_seq = 0

    def connection(self) -> _FakeConn:
        return _FakeConn(self)

    def next_doc_id(self) -> int:
        self._doc_seq += 1
        return self._doc_seq

    def next_ver_id(self) -> int:
        self._ver_seq += 1
        return self._ver_seq

    def next_time(self) -> datetime:
        self._time_seq += 1
        return _BASE_TIME + timedelta(seconds=self._time_seq)

    def active_doc(self, kind: str, name: str) -> dict | None:
        return next((d for d in self.documents if d["kind"] == kind and d["name"] == name and d["is_active"]), None)

    def version_row(self, doc_id: int, version: int) -> dict | None:
        return next((v for v in self.versions if v["document_id"] == doc_id and v["version"] == version), None)


def serve_fake_versioning_pg(monkeypatch: pytest.MonkeyPatch) -> FakeVersioningPg:
    """A fresh ``FakeVersioningPg`` served as the versioning store's Postgres, the default database turned on."""
    fake = FakeVersioningPg()
    serve_fake_postgres(monkeypatch, store_module, fake)
    return fake


def serve_backup_over(pg: FakeVersioningPg, monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve the versioned-document backup's Postgres over the same in-memory tables the store's ``pg`` holds."""
    fake = serve_fake_versioning_backup_pg(monkeypatch)
    fake.documents = pg.documents
    fake.versions = pg.versions


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> FakeVersioningBackupPg:
    """The versioned-document backup's Postgres fake, served fresh for the test."""
    return serve_fake_versioning_backup_pg(monkeypatch)
