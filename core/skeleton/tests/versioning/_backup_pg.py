"""A stateful in-memory model of the ``versioned_documents`` and ``versioned_document_versions`` tables that
the versioned-document backup's export and import SQL runs against, served at the backup's ``client_ctx``."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_kit.clients.impl.postgres import Json

import tai42_skeleton.versioning.backup as versioning_backup

from .._fakes.client_ctx import serve_fake_postgres

ROW_CREATED_AT = datetime(2024, 1, 1, tzinfo=UTC)


def _unwrap(value: Any) -> Any:
    return value.obj if isinstance(value, Json) else value


class _FakeCursor:
    def __init__(self, pg: FakeVersioningBackupPg) -> None:
        self._pg = pg
        self._one: Any = None
        self._all: list = []

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def execute(self, sql: str, params: tuple = ()) -> None:
        norm = " ".join(sql.split())
        pg = self._pg
        self._one = None
        self._all = []

        if norm.startswith(
            "SELECT id, kind, name, active_version, is_active, created_at, ownership FROM versioned_documents"
        ):
            self._all = [
                (d["id"], d["kind"], d["name"], d["active_version"], d["is_active"], d["created_at"], d["ownership"])
                for d in sorted(pg.documents, key=lambda d: d["id"])
            ]
        elif norm.startswith(
            "SELECT id, document_id, version, body, tags, created_at FROM versioned_document_versions"
        ):
            self._all = [
                (v["id"], v["document_id"], v["version"], v["body"], list(v["tags"]), v["created_at"])
                for v in sorted(pg.versions, key=lambda v: v["id"])
            ]
        elif norm.startswith("SELECT id FROM versioned_document_versions"):
            self._all = [(v["id"],) for v in pg.versions]
        elif norm.startswith("SELECT id FROM versioned_documents"):
            self._all = [(d["id"],) for d in pg.documents]
        elif norm.startswith("INSERT INTO versioned_documents"):
            doc_id, kind, name, active_version, is_active, created_at, ownership = params
            existing = next((d for d in pg.documents if d["id"] == doc_id), None)
            row = {
                "id": doc_id,
                "kind": kind,
                "name": name,
                "active_version": active_version,
                "is_active": is_active,
                "created_at": created_at,
                "ownership": None if ownership is None else ownership.obj,
            }
            if existing is not None:
                existing.update(row)
            else:
                pg.documents.append(row)
        elif norm.startswith("INSERT INTO versioned_document_versions"):
            ver_id, document_id, version, body, tags, created_at = params
            row = {
                "id": ver_id,
                "document_id": document_id,
                "version": version,
                "body": _unwrap(body),
                "tags": list(tags),
                "created_at": created_at,
            }
            existing = next((v for v in pg.versions if v["id"] == ver_id), None)
            if existing is not None:
                existing.update(row)
            else:
                pg.versions.append(row)
        elif norm.startswith("SELECT setval"):
            # Sequence bump — nothing to model in-memory; accept and return a value.
            self._one = (0,)
        else:
            raise AssertionError(f"unhandled SQL in fake: {norm!r}")

    async def fetchone(self) -> Any:
        return self._one

    async def fetchall(self) -> list:
        return self._all


class FakeVersioningBackupConn:
    def __init__(self, pg: FakeVersioningBackupPg) -> None:
        self._pg = pg

    async def __aenter__(self) -> FakeVersioningBackupConn:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    autocommit = False

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._pg)


class FakeVersioningBackupPg:
    def __init__(self) -> None:
        self.documents: list[dict] = []
        self.versions: list[dict] = []

    def connection(self) -> FakeVersioningBackupConn:
        return FakeVersioningBackupConn(self)


def serve_fake_versioning_backup_pg(monkeypatch: pytest.MonkeyPatch) -> FakeVersioningBackupPg:
    """A fresh ``FakeVersioningBackupPg`` served as the versioned-document backup's Postgres."""
    fake = FakeVersioningBackupPg()
    serve_fake_postgres(monkeypatch, versioning_backup, fake)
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
