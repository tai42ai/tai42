"""The versioned-document fake Postgres with the publications' settings beside it, one database as the stores have it.

A transaction that raises restores the settings with the documents, a document's delete takes its row
with it, and a second row of one ``domain`` is refused by the constraint's name.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg.errors import ForeignKeyViolation, UniqueViolation
from tai42_kit.clients.impl.postgres_testing import Query, statement_text

from .._deployment_settings import turn_default_database_on
from ..versioning.conftest import VERSIONING_TABLES, FakeVersioningPg, _FakeConn, _FakeCursor, _FakeTxn
from .skeleton_pg import serve_skeleton_pg

_PUBLICATION_READS = (
    "SELECT 1 FROM versioned_documents WHERE id",
    "SELECT d.id, d.name, d.ownership",
    "SELECT d.name FROM versioned_documents d JOIN",
    "SELECT v.version, v.body, v.tags",
    "SELECT COUNT(*) FROM versioned_documents d",
)


class _DomainViolation(UniqueViolation):
    """A second row of one domain, as psycopg reports it."""

    diag: Any = SimpleNamespace(constraint_name="publication_settings_domain_unique")


class _Txn(_FakeTxn):
    _pg: FakePublicationsPg

    async def __aenter__(self) -> _Txn:
        await super().__aenter__()
        self._settings = copy.deepcopy(self._pg.settings)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            self._pg.settings = self._settings
        return await super().__aexit__(exc_type, exc, tb)


class _Cursor(_FakeCursor):
    _pg: FakePublicationsPg

    async def _execute(self, sql: Query, params: tuple = ()) -> None:
        text = statement_text(sql)
        norm = " ".join(text.split())
        if not self._is_the_publications(norm):
            await super()._execute(text, params)
            standing = {document["id"] for document in self._pg.documents}
            self._pg.settings = {key: row for key, row in self._pg.settings.items() if key in standing}
            return
        pg = self._pg
        pg.executed.append(norm)
        if pg.fault is not None and norm.startswith(pg.fault[0]):
            raise pg.fault[1]
        self._all = self._answer(norm, params)
        self._one = self._all[0] if self._all else None

    @staticmethod
    def _is_the_publications(norm: str) -> bool:
        return "publication_settings" in norm or norm.startswith(_PUBLICATION_READS)

    def _answer(self, norm: str, params: tuple) -> list[tuple]:
        pg = self._pg
        if norm.startswith("SELECT 1 FROM versioned_documents WHERE id = %s FOR UPDATE"):
            return [(1,) for document in pg.documents if document["id"] == params[0]]
        if norm.startswith("SELECT tools, sandbox_profile, target, domain, test_token FROM publication_settings"):
            return [pg.settings[params[0]]] if params[0] in pg.settings else []
        if norm.startswith("SELECT d.name, s.tools"):
            names = {document["id"]: document["name"] for document in pg.documents}
            return sorted((names[key], *row) for key, row in pg.settings.items())
        if norm.startswith("SELECT d.name FROM versioned_documents d JOIN"):
            kind, name, store = params
            others = {row[0]: row[1] for row in self._live(kind) if row[1] != name}
            holders = [row["document_id"] for row in pg.versions if row["body"].get("store") == store]
            return [(others[holder],) for holder in holders if holder in others][:1]
        if norm.startswith("INSERT INTO publication_settings"):
            return self._put(*params)
        if norm.startswith("DELETE FROM publication_settings"):
            pg.settings.pop(params[0], None)
            return []
        if norm.startswith("SELECT v.version, v.body, v.tags"):
            document_id, preview = params
            [active] = [document["active_version"] for document in pg.documents if document["id"] == document_id]
            return [
                (row["version"], row["body"], row["tags"], row["created_at"], row["version"] == active)
                for row in pg.versions
                if row["document_id"] == document_id and row["body"].get("preview") == preview
            ]
        if norm.startswith("SELECT COUNT(*)"):
            kind, owners, body_kind = params
            return [(sum(row[2]["owner"] in owners and row[4]["kind"] == body_kind for row in self._live(kind)),)]
        kind, *asked = params
        rows = self._live(kind)
        if "domain = %s" in norm:
            return [row for row in rows if pg.settings.get(row[0], (None,) * 5)[3] == asked[0]]
        if "d.name = %s" in norm:
            return [row for row in rows if row[1] == asked[0]]
        assert norm.endswith("ORDER BY d.name"), f"unhandled SQL in fake: {norm!r}"
        return sorted(rows, key=lambda row: row[1])

    def _put(self, document_id: int, *columns: Any) -> list[tuple]:
        settings = self._pg.settings
        if not any(document["id"] == document_id for document in self._pg.documents):
            raise ForeignKeyViolation("no such document")
        domain = columns[3]
        if domain is not None and any(key != document_id and row[3] == domain for key, row in settings.items()):
            raise _DomainViolation
        settings[document_id] = columns
        return []

    def _live(self, kind: str) -> list[tuple[int, str, Any, int, Any]]:
        """Each active document of ``kind``: its id, name, ownership, active version and that version's body."""
        live = []
        for document in self._pg.documents:
            if document["kind"] == kind and document["is_active"]:
                row = self._pg.version_row(document["id"], document["active_version"])
                assert row is not None
                live.append(
                    (document["id"], document["name"], document["ownership"], document["active_version"], row["body"])
                )
        return live


class _Conn(_FakeConn):
    _pg: FakePublicationsPg

    def cursor(self) -> _Cursor:
        return _Cursor(self._pg, self)

    def transaction(self) -> _Txn:
        return _Txn(self._pg, self)


class FakePublicationsPg(FakeVersioningPg):
    """The fake's tables and ``settings``: the columns of ``publication_settings`` by the document's id."""

    def __init__(self) -> None:
        super().__init__()
        self.settings: dict[int, tuple] = {}

    def connection(self) -> _Conn:
        return _Conn(self)


def serve_fake_publications_pg(monkeypatch: pytest.MonkeyPatch) -> FakePublicationsPg:
    """A fresh fake served as the Postgres of the publications and of every versioned document, the default
    database turned on."""
    turn_default_database_on(monkeypatch)
    return serve_publications(monkeypatch, FakePublicationsPg())


def serve_publications(monkeypatch: pytest.MonkeyPatch, fake: FakePublicationsPg) -> FakePublicationsPg:
    """``fake`` served as the tables of the publications and of every versioned document."""
    serve_skeleton_pg(monkeypatch, fake, *VERSIONING_TABLES, "publication_settings", claims=_PUBLICATION_READS)
    return fake
