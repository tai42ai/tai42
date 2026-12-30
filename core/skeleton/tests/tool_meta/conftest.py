"""A stateful in-memory fake Postgres for the tool-metadata store tests.

``FakeToolMetaPg`` models the two tables the overlay store touches
(``tool_folders`` — a tree of real folder entities, and ``tool_meta`` — a per-tool
overlay row) and interprets the store's EXACT SQL by normalized text,
monkeypatched in over the pooled ``client_ctx`` so the REAL
:class:`~tai42_skeleton.tool_meta.store.PostgresToolMetaStore` runs against it with
no live database. It is faithful to the Postgres semantics the store leans on:

* the ``tool_folders_parent_name_unique`` constraint is enforced with
  ``NULLS NOT DISTINCT`` — two folders sharing a ``(parent_id, name)`` collide
  (root folders share the ``None`` parent, so duplicate root names collide too);
  the fake raises a real ``psycopg.errors.UniqueViolation`` on the offending
  INSERT/UPDATE, which the store maps to :class:`FolderNameConflictError`;
* a folder id is a ``UUID`` column: any spelling of a UUID names its folder, and text that is
  no UUID raises ``psycopg.errors.InvalidTextRepresentation``;
* ``tool_meta`` is keyed by ``tool_name`` (a PK), and ``upsert_meta``'s
  ``ON CONFLICT (tool_name) DO UPDATE`` re-writes the mutable overlay columns;
* ``transaction()`` snapshots both tables on enter and RESTORES them on an
  exception (a real rollback), so a raising multi-statement change leaves no
  orphan;
* a statement that raises INSIDE an open transaction poisons it exactly as real
  Postgres does — every later ``execute`` on that transaction raises
  ``psycopg.errors.InFailedSqlTransaction`` until the transaction unwinds (a
  rollback), so a store path that queries after a caught error is caught here too.

The same fake backs the router tests (imported from there), which drive the live
store through the operation/route layer.
"""

from __future__ import annotations

import copy
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

import pytest
from fastmcp.tools import Tool
from psycopg.errors import InFailedSqlTransaction, InvalidTextRepresentation, UniqueViolation
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.testing import client_ctx_by_class

import tai42_skeleton.tool_meta.store as store_module
from tai42_skeleton.app import instance
from tai42_skeleton.tool_meta.store import PostgresToolMetaStore
from tai42_skeleton.tools.binding.surface import add_surface_tool

from .._fakes.client_ctx import serve_fake_postgres
from .._fakes.mcp_surface import clean_server

__all__ = ["clean_server"]


def _uuid_param(value: str) -> str:
    """``value`` as the ``UUID`` column reads it: its canonical text, or the cast error."""
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise InvalidTextRepresentation(f"invalid input syntax for type uuid: {value!r}") from exc


class _FakeTxn:
    """Snapshot-and-restore savepoint: rolls both tables back on any exception, so
    a multi-statement mutation that raises leaves the store state untouched, and
    clears the connection's failed-transaction flag on unwind (the rollback)."""

    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn
        self._pg = conn._pg
        self._snapshot: tuple[dict[str, dict], dict[str, dict]] | None = None

    async def __aenter__(self) -> _FakeTxn:
        self._snapshot = (copy.deepcopy(self._pg.folders), copy.deepcopy(self._pg.meta))
        self._conn._in_txn = True
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        if exc_type is not None and self._snapshot is not None:
            self._pg.folders, self._pg.meta = self._snapshot
        self._conn._in_txn = False
        self._conn._failed = False
        return False


class _FakeCursor:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn
        self._pg = conn._pg
        self._one: Any = None
        self._all: list[Any] = []

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        # An open transaction that already saw a statement raise is aborted: every
        # further statement fails until rollback, exactly as real Postgres does.
        if self._conn._failed:
            raise InFailedSqlTransaction()
        try:
            await self._dispatch(sql, params)
        except Exception:
            if self._conn._in_txn:
                self._conn._failed = True
            raise

    async def _dispatch(self, sql: str, params: tuple[Any, ...]) -> None:
        norm = " ".join(sql.split())
        pg = self._pg
        self._one = None
        self._all = []

        # -- tool_folders writes ---------------------------------------------
        if norm.startswith("INSERT INTO tool_folders"):
            name, parent_id = params
            pg.reject_folder_name_conflict(name, parent_id, exclude=None)
            folder = {"id": pg.new_folder_id(), "name": name, "parent_id": parent_id}
            pg.folders[folder["id"]] = folder
            self._one = (folder["id"], folder["name"], folder["parent_id"])
        elif norm.startswith("UPDATE tool_folders SET name"):
            name, folder_id = params
            folder = pg.folders[folder_id]
            pg.reject_folder_name_conflict(name, folder["parent_id"], exclude=folder_id)
            folder["name"] = name
            self._one = (folder["id"], folder["name"], folder["parent_id"])
        elif norm.startswith("UPDATE tool_folders SET parent_id"):
            parent_id, folder_id = params
            folder = pg.folders[folder_id]
            pg.reject_folder_name_conflict(folder["name"], parent_id, exclude=folder_id)
            folder["parent_id"] = parent_id
            self._one = (folder["id"], folder["name"], folder["parent_id"])
        elif norm.startswith("DELETE FROM tool_folders WHERE id"):
            (folder_id,) = params
            pg.folders.pop(folder_id, None)

        # -- tool_folders reads ----------------------------------------------
        elif norm == "SELECT id, name, parent_id FROM tool_folders ORDER BY name":
            self._all = [
                (f["id"], f["name"], f["parent_id"]) for f in sorted(pg.folders.values(), key=lambda f: f["name"])
            ]
        elif norm == "SELECT id, name, parent_id FROM tool_folders WHERE id = %s FOR UPDATE":
            (folder_id,) = params
            folder = pg.folders.get(_uuid_param(folder_id))
            self._one = None if folder is None else (folder["id"], folder["name"], folder["parent_id"])
        elif norm.startswith("WITH RECURSIVE ancestors"):
            start_id, sought_id = params
            seen: set[str] = set()
            cursor: str | None = _uuid_param(start_id)
            while cursor is not None and cursor not in seen:
                seen.add(cursor)
                cursor = pg.folders[cursor]["parent_id"]
            self._one = (1,) if _uuid_param(sought_id) in seen else None
        elif norm == "SELECT pg_advisory_xact_lock(%s)":
            self._one = (None,)
        elif norm == "SELECT 1 FROM tool_folders WHERE parent_id = %s LIMIT 1":
            (parent_id,) = params
            self._one = (1,) if any(f["parent_id"] == parent_id for f in pg.folders.values()) else None
        elif norm == "SELECT 1 FROM tool_meta WHERE folder_id = %s LIMIT 1":
            (folder_id,) = params
            self._one = (1,) if any(m["folder_id"] == folder_id for m in pg.meta.values()) else None

        # -- tool_meta writes ------------------------------------------------
        elif norm == (
            "INSERT INTO tool_meta (tool_name) VALUES (%s) "
            "ON CONFLICT (tool_name) DO UPDATE SET tool_name = EXCLUDED.tool_name "
            "RETURNING display_name, folder_id, tags, hidden, badges"
        ):
            # ``merge_meta`` locks-or-creates the row in ONE statement: the no-op
            # ``DO UPDATE`` takes the row lock (a real Postgres would then block a
            # concurrent delete) and RETURNS the current columns for the merge base.
            (tool_name,) = params
            row = pg.meta.setdefault(
                tool_name,
                {
                    "tool_name": tool_name,
                    "display_name": None,
                    "folder_id": None,
                    "tags": [],
                    "hidden": None,
                    "badges": [],
                },
            )
            self._one = (row["display_name"], row["folder_id"], list(row["tags"]), row["hidden"], list(row["badges"]))
        elif norm.startswith("UPDATE tool_meta SET display_name"):
            display_name, folder_id, tags, hidden, badges, tool_name = params
            row = pg.meta[tool_name]
            row.update(
                {
                    "display_name": display_name,
                    "folder_id": folder_id,
                    "tags": list(tags),
                    "hidden": hidden,
                    "badges": list(badges),
                }
            )
            self._one = pg.meta_tuple(tool_name)
        elif norm.startswith("INSERT INTO tool_meta"):
            tool_name, display_name, folder_id, tags, hidden, badges = params
            pg.meta[tool_name] = {
                "tool_name": tool_name,
                "display_name": display_name,
                "folder_id": folder_id,
                "tags": list(tags),
                "hidden": hidden,
                "badges": list(badges),
            }
            self._one = pg.meta_tuple(tool_name)
        elif norm.startswith("DELETE FROM tool_meta WHERE tool_name"):
            (tool_name,) = params
            pg.meta.pop(tool_name, None)
        elif norm.startswith("UPDATE tool_meta SET tool_name"):
            new_name, old_name = params
            row = pg.meta.pop(old_name, None)
            if row is not None:
                row["tool_name"] = new_name
                pg.meta[new_name] = row

        # -- tool_meta reads -------------------------------------------------
        elif (
            norm
            == "SELECT tool_name, display_name, folder_id, tags, hidden, badges FROM tool_meta WHERE tool_name = %s"
        ):
            (tool_name,) = params
            self._one = pg.meta_tuple(tool_name)
        elif (
            norm == "SELECT tool_name, display_name, folder_id, tags, hidden, badges FROM tool_meta ORDER BY tool_name"
        ):
            self._all = [pg.meta_tuple(name) for name in sorted(pg.meta)]
        else:
            raise AssertionError(f"unhandled SQL in fake: {norm!r}")

    async def fetchone(self) -> Any:
        return self._one

    async def fetchall(self) -> list[Any]:
        return self._all


class _FakeConn:
    def __init__(self, pg: FakeToolMetaPg) -> None:
        self._pg = pg
        self._in_txn = False
        self._failed = False

    async def __aenter__(self) -> _FakeConn:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def transaction(self) -> _FakeTxn:
        return _FakeTxn(self)

    autocommit = False

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)


class _FakePool:
    def __init__(self, pg: FakeToolMetaPg) -> None:
        self._pg = pg

    @asynccontextmanager
    async def connection(self):
        yield _FakeConn(self._pg)


class FakeToolMetaPg:
    """In-memory ``tool_folders`` + ``tool_meta`` the store's SQL runs against."""

    def __init__(self) -> None:
        self.folders: dict[str, dict[str, Any]] = {}
        self.meta: dict[str, dict[str, Any]] = {}

    def new_connection(self) -> _FakeConn:
        return _FakeConn(self)

    def new_folder_id(self) -> str:
        return str(uuid.uuid4())

    def reject_folder_name_conflict(self, name: str, parent_id: str | None, *, exclude: str | None) -> None:
        """Raise a real ``UniqueViolation`` when another folder already holds
        ``(parent_id, name)`` — the ``NULLS NOT DISTINCT`` sibling-uniqueness the
        store maps to :class:`FolderNameConflictError`. ``exclude`` skips the row
        being updated in place."""
        for folder_id, folder in self.folders.items():
            if folder_id == exclude:
                continue
            if folder["parent_id"] == parent_id and folder["name"] == name:
                raise UniqueViolation()

    def meta_tuple(self, tool_name: str) -> tuple[Any, ...] | None:
        row = self.meta.get(tool_name)
        if row is None:
            return None
        return (
            row["tool_name"],
            row["display_name"],
            row["folder_id"],
            list(row["tags"]),
            row["hidden"],
            list(row["badges"]),
        )


def make_pg_ctx(pg: FakeToolMetaPg) -> Callable[..., AbstractAsyncContextManager[_FakePool]]:
    """A ``client_ctx`` stand-in yielding a fake pool over ``pg`` for a ``PostgresClient``."""
    return client_ctx_by_class({PostgresClient: _FakePool(pg)})


def serve_fake_tool_meta_pg(monkeypatch: pytest.MonkeyPatch) -> FakeToolMetaPg:
    """A fresh ``FakeToolMetaPg`` served as the tool-meta store's Postgres, the default database turned on."""
    fake = FakeToolMetaPg()
    serve_fake_postgres(monkeypatch, store_module, _FakePool(fake))
    return fake


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> FakeToolMetaPg:
    return serve_fake_tool_meta_pg(monkeypatch)


@pytest.fixture
def store() -> PostgresToolMetaStore:
    return PostgresToolMetaStore()


def _overlaid(text: str) -> str:
    """Answer the text given."""
    return text


@pytest.fixture
def weather_and_echo_bound(clean_server: None) -> None:
    """The tools ``weather`` and ``echo`` bound on the process app, removed after the test."""
    for name in ("weather", "echo"):
        add_surface_tool(instance.app._fast_mcp, Tool.from_function(_overlaid, name=name))
