"""A stateful in-memory model of the ``versioned_documents`` and ``versioned_document_versions`` tables that
the versioned-document backup's export and import SQL runs against."""

from __future__ import annotations

import copy
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Final

import pytest
from psycopg.errors import UniqueViolation
from tai42_kit.clients.impl.postgres import Json

from .._deployment_settings import turn_default_database_on
from .._fakes.skeleton_pg import serve_skeleton_pg

ROW_CREATED_AT = datetime(2024, 1, 1, tzinfo=UTC)

#: The starts of the backup's own statements: a store's fake may serve the same tables beside it.
_STATEMENTS: Final = (
    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
    "SELECT id, kind, name, active_version, is_active, created_at, ownership FROM versioned_documents ORDER BY id",
    "SELECT id, document_id, version, body, tags, created_at FROM versioned_document_versions",
    "SELECT kind, name, is_active, created_at FROM versioned_documents",
    "SELECT id, active_version, ownership FROM versioned_documents",
    "SELECT version, body FROM versioned_document_versions",
    "INSERT INTO versioned_documents (kind, name, active_version, is_active,",
    "INSERT INTO versioned_document_versions (document_id, version, body, tags, created_at)",
    "UPDATE versioned_documents SET active_version = %s, ownership",
)


def _unwrap(value: Any) -> Any:
    return value.obj if isinstance(value, Json) else value


class _FakeCursor:
    def __init__(self, conn: FakeVersioningBackupConn) -> None:
        self._conn = conn
        self._rows: list = []

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def execute(self, sql: str, params: tuple = ()) -> None:
        norm = " ".join(sql.split())
        pg = self._conn.pg
        documents, versions = self._conn.read_tables()
        self._rows = []

        if norm.startswith("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"):
            self._conn.take_snapshot()
        elif norm.startswith(
            "SELECT id, kind, name, active_version, is_active, created_at, ownership FROM versioned_documents"
        ):
            self._rows = [
                (d["id"], d["kind"], d["name"], d["active_version"], d["is_active"], d["created_at"], d["ownership"])
                for d in sorted(documents, key=lambda d: d["id"])
            ]
            if pg.after_documents_read is not None:
                pg.after_documents_read()
        elif norm.startswith(
            "SELECT id, document_id, version, body, tags, created_at FROM versioned_document_versions"
        ):
            self._rows = [
                (v["id"], v["document_id"], v["version"], v["body"], list(v["tags"]), v["created_at"])
                for v in sorted(versions, key=lambda v: v["id"])
            ]
        elif norm == "SELECT kind, name, is_active, created_at FROM versioned_documents":
            self._rows = [(d["kind"], d["name"], d["is_active"], d["created_at"]) for d in documents]
        elif norm.startswith("SELECT id, active_version, ownership FROM versioned_documents WHERE kind = %s"):
            self._rows = [
                (d["id"], d["active_version"], d["ownership"])
                for d in documents
                if (d["kind"], d["name"]) == params and d["is_active"]
            ]
        elif norm == "SELECT version, body FROM versioned_document_versions WHERE document_id = %s":
            self._rows = [(v["version"], v["body"]) for v in versions if (v["document_id"],) == params]
        elif norm.startswith("INSERT INTO versioned_documents"):
            kind, name, active_version, is_active, created_at, ownership = params
            if is_active and any((d["kind"], d["name"]) == (kind, name) and d["is_active"] for d in documents):
                raise UniqueViolation("versioned_documents_active_name_unique")
            doc_id = _next_id(documents)
            documents.append(
                {
                    "id": doc_id,
                    "kind": kind,
                    "name": name,
                    "active_version": active_version,
                    "is_active": is_active,
                    "created_at": created_at,
                    "ownership": _unwrap(ownership),
                }
            )
            self._rows = [(doc_id,)]
        elif norm.startswith("INSERT INTO versioned_document_versions"):
            document_id, version, body, tags, created_at = params
            if any((v["document_id"], v["version"]) == (document_id, version) for v in versions):
                raise UniqueViolation("versioned_document_versions_doc_version_unique")
            versions.append(
                {
                    "id": _next_id(versions),
                    "document_id": document_id,
                    "version": version,
                    "body": _unwrap(body),
                    "tags": list(tags),
                    "created_at": created_at,
                }
            )
        elif norm == "UPDATE versioned_documents SET active_version = %s, ownership = %s WHERE id = %s":
            active_version, ownership, doc_id = params
            (document,) = [d for d in documents if d["id"] == doc_id]
            document.update(active_version=active_version, ownership=_unwrap(ownership))
        else:
            raise AssertionError(f"unhandled SQL in fake: {norm!r}")

    async def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    async def fetchall(self) -> list:
        return self._rows


def _next_id(rows: list[dict]) -> int:
    return max((row["id"] for row in rows), default=0) + 1


class FakeVersioningBackupConn:
    def __init__(self, pg: FakeVersioningBackupPg) -> None:
        self.pg = pg
        self._snapshot: tuple[list[dict], list[dict]] | None = None

    async def __aenter__(self) -> FakeVersioningBackupConn:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    autocommit = False

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        try:
            yield
        finally:
            self._snapshot = None

    def take_snapshot(self) -> None:
        self._snapshot = copy.deepcopy((self.pg.documents, self.pg.versions))

    def read_tables(self) -> tuple[list[dict], list[dict]]:
        """The document and version rows a statement sees: the transaction's snapshot, else what stands."""
        return self._snapshot or (self.pg.documents, self.pg.versions)

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)


class FakeVersioningBackupPg:
    def __init__(self) -> None:
        self.documents: list[dict] = []
        self.versions: list[dict] = []
        #: Run once a statement has read every document row, as another connection's write would.
        self.after_documents_read: Callable[[], None] | None = None

    def connection(self) -> FakeVersioningBackupConn:
        return FakeVersioningBackupConn(self)


def serve_fake_versioning_backup_pg(monkeypatch: pytest.MonkeyPatch) -> FakeVersioningBackupPg:
    """A fresh ``FakeVersioningBackupPg`` served the versioned-document backup's statements."""
    turn_default_database_on(monkeypatch)
    return serve_versioning_backup(monkeypatch, FakeVersioningBackupPg())


def serve_versioning_backup(monkeypatch: pytest.MonkeyPatch, fake: FakeVersioningBackupPg) -> FakeVersioningBackupPg:
    """``fake`` served the versioned-document backup's statements."""
    serve_skeleton_pg(monkeypatch, fake, claims=_STATEMENTS)
    return fake


def seed_versioned_documents(pg: FakeVersioningBackupPg) -> None:
    """Two kinds, multiple versions, non-trivial active pointers, plus a
    soft-deleted ghost — the state the round-trip must restore intact."""
    # kind=record "wv": v1,v2,v3 with active pointer rolled back to 2. A kind that registers
    # no restore check, so the round-trip is about the SQL alone.
    pg.documents.append(
        {
            "id": 1,
            "kind": "record",
            "name": "wv",
            "active_version": 2,
            "is_active": True,
            "created_at": ROW_CREATED_AT,
            "ownership": None,
        }
    )
    for n, units in ((1, "a"), (2, "b"), (3, "c")):
        pg.versions.append(
            {
                "id": n,
                "document_id": 1,
                "version": n,
                "body": {"units": units},
                "tags": ["cat"],
                "created_at": ROW_CREATED_AT,
            }
        )
    # kind=ac_policy "guard": v1,v2 active at 2 — proves kind-agnostic coverage.
    pg.documents.append(
        {
            "id": 2,
            "kind": "ac_policy",
            "name": "guard",
            "active_version": 2,
            "is_active": True,
            "created_at": ROW_CREATED_AT,
            "ownership": None,
        }
    )
    pg.versions.append(
        {"id": 4, "document_id": 2, "version": 1, "body": {"rule": "x"}, "tags": [], "created_at": ROW_CREATED_AT}
    )
    pg.versions.append(
        {"id": 5, "document_id": 2, "version": 2, "body": {"rule": "y"}, "tags": [], "created_at": ROW_CREATED_AT}
    )
    # A soft-deleted ghost of "wv" with its own history — audit rows survive too.
    pg.documents.append(
        {
            "id": 3,
            "kind": "record",
            "name": "wv",
            "active_version": 1,
            "is_active": False,
            "created_at": ROW_CREATED_AT,
            "ownership": None,
        }
    )
    pg.versions.append(
        {"id": 6, "document_id": 3, "version": 1, "body": {"units": "old"}, "tags": [], "created_at": ROW_CREATED_AT}
    )
