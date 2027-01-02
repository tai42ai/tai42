"""A stateful fake Postgres for the runs-index store tests.

Mirrors the versioned-document store test pattern: an in-memory stand-in that models
the ``run_index`` and ``run_calls`` tables and interprets the store's SQL by normalized prefix.
It is faithful to the Postgres semantics
the store leans on:

* ``transaction()`` restores the tables when its block raises;
* the ``run_id`` PRIMARY KEY rejects a duplicate INSERT (``UniqueViolation``);
* ``UPDATE ... trace_id = COALESCE(%s, trace_id)`` fills only a NULL trace id;
* ``UPDATE ... interaction_id = COALESCE(interaction_id, %s)`` is first-set-wins —
  a park id at the terminal write never clobbers a resume origin captured at START;
* ``UPDATE ... resumed_interactions = COALESCE(%s::jsonb, resumed_interactions)`` sets
  the list the terminal write carries and keeps the START default (``[]``) on a NULL
  arg, so the NOT NULL column is never nulled; the START insert leaves it at the default;
* the scoped list reads its named params: the rows the reader reads whole (every row, a
  restricted key's own, an unrestricted reader's own) and, for an unrestricted reader, the
  rows of the presets it reads; a filter on a field only a whole read shows matches only a
  row read whole; newest-first over ``(started_at, order_key)``, after the cursor's position, at
  most ``limit`` rows;
* the ``order_key`` column takes a random UUID at insert, as its ``gen_random_uuid()`` default does;
* ``UPDATE ... attempts = COALESCE(%s::jsonb, attempts)`` likewise sets the attempts;
* a nested call's entry is inserted for a run the table holds, and for no other; a run's entries are read in the
  order they were inserted and go with the run (``ON DELETE CASCADE``);
* each usage figure of the terminal write is added to the row's, a NULL on either side keeping the other.

Timestamps written as ISO strings are parsed to ``datetime`` so range filters, order,
and the prune cutoff compare as the real ``timestamptz`` column would; reads yield
``datetime`` back, which the store's ``_iso`` renders.
"""

from __future__ import annotations

import copy
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Final

import pytest
from psycopg.errors import UniqueViolation
from tai42_kit.clients.impl.postgres_testing import Query, statement_text

from .._deployment_settings import turn_default_database_on
from .._fakes.skeleton_pg import serve_skeleton_pg


def _dt(value: Any) -> Any:
    """Parse an ISO string param to ``datetime`` (a ``datetime`` param passes through);
    the fake stores timestamps as ``datetime`` so ranges/order match Postgres."""
    return datetime.fromisoformat(value) if isinstance(value, str) else value


RUN_INDEX_TABLES: Final = ("run_index", "run_calls")

# The columns the store's list statement selects, in its order.
_COLUMNS = (
    "run_id",
    "kind",
    "door",
    "principal",
    "key",
    "tool_name",
    "preset_name",
    "preset_version",
    "trace_id",
    "session_id",
    "turn",
    "interaction_id",
    "outcome",
    "error",
    "started_at",
    "ended_at",
    "cost_usd",
    "input_tokens",
    "output_tokens",
    "attempts",
    "connections",
    "resumed_interactions",
    "order_key",
)


def _added(figure: Any, reported: Any) -> Any:
    """``COALESCE(figure + reported, figure, reported)``."""
    if figure is None:
        return reported
    return figure if reported is None else figure + reported


def _reads_whole(row: dict, params: dict) -> bool:
    """The store's whole-read predicate: every row, the rows a restricted key is, or an unrestricted reader's own."""
    if params["every"]:
        return True
    if params["key"] is not None:
        return row["key"] == params["key"]
    return params["principal"] is not None and row["principal"] == params["principal"]


class _FakeCursor:
    def __init__(self, pg: FakeRunIndexPg) -> None:
        self._pg = pg
        self.rowcount = 0
        self._all: list = []

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def execute(self, query: Query, params: Any = ()) -> _FakeCursor:
        """Run ``query`` on the fake's rows; the cursor itself, as psycopg's ``execute`` returns it."""
        norm = " ".join(statement_text(query).split())
        pg = self._pg
        pg.executed.append(norm)
        self._all = []
        self.rowcount = 0

        if norm.startswith("INSERT INTO run_index"):
            (
                run_id,
                kind,
                door,
                principal,
                key,
                tool_name,
                preset_name,
                preset_version,
                trace_id,
                interaction_id,
                started_at,
                session_id,
                turn,
                connections,
            ) = params
            if any(r["run_id"] == run_id for r in pg.rows):
                raise UniqueViolation("duplicate run_id")
            pg.rows.append(
                {
                    "run_id": run_id,
                    "kind": kind,
                    "door": door,
                    "principal": principal,
                    "key": key,
                    "tool_name": tool_name,
                    "preset_name": preset_name,
                    "preset_version": preset_version,
                    "trace_id": trace_id,
                    "session_id": session_id,
                    "turn": turn,
                    "interaction_id": interaction_id,
                    "outcome": "running",
                    "error": None,
                    "started_at": _dt(started_at),
                    "ended_at": None,
                    "cost_usd": None,
                    "input_tokens": None,
                    "output_tokens": None,
                    "connections": connections.obj,
                    # The START insert does not name these JSONB NOT NULL DEFAULT '[]' columns.
                    "attempts": [],
                    "resumed_interactions": [],
                    "order_key": str(uuid.uuid4()),
                }
            )
        elif norm.startswith("UPDATE run_index SET"):
            (
                outcome,
                error,
                ended_at,
                trace_id,
                interaction_id,
                resumed_interactions,
                attempts,
                connections,
                cost_usd,
                input_tokens,
                output_tokens,
                run_id,
            ) = params
            for r in pg.rows:
                if r["run_id"] == run_id:
                    r["outcome"] = outcome
                    r["error"] = error
                    r["ended_at"] = _dt(ended_at)
                    if trace_id is not None:  # COALESCE(%s, trace_id) — a set param wins, NULL keeps
                        r["trace_id"] = trace_id
                    if r["interaction_id"] is None:  # COALESCE(interaction_id, %s) — first-set wins
                        r["interaction_id"] = interaction_id
                    # COALESCE(%s::jsonb, column): the store wraps a list in psycopg's ``Json``
                    # adapter; the fake reads the underlying list back, as Postgres returns it parsed.
                    if resumed_interactions is not None:
                        r["resumed_interactions"] = resumed_interactions.obj
                    if attempts is not None:
                        r["attempts"] = attempts.obj
                    if connections is not None:
                        r["connections"] = connections.obj
                    r["cost_usd"] = _added(r["cost_usd"], cost_usd)
                    r["input_tokens"] = _added(r["input_tokens"], input_tokens)
                    r["output_tokens"] = _added(r["output_tokens"], output_tokens)
                    self.rowcount = 1
        elif norm.startswith("INSERT INTO run_calls"):
            entry, run_id = params
            if any(r["run_id"] == run_id for r in pg.rows):
                pg.calls.append((run_id, json.loads(entry.dumps(entry.obj))))
                self.rowcount = 1
        elif norm.startswith("SELECT run_id, entry FROM run_calls WHERE run_id = ANY(%s)"):
            (run_ids,) = params
            self._all = [(run_id, entry) for run_id, entry in pg.calls if run_id in run_ids]
        elif norm.startswith("SELECT run_id, kind, door") and norm.endswith("FROM run_index WHERE run_id = %s"):
            (run_id,) = params
            self._all = [tuple(r[column] for column in _COLUMNS) for r in pg.rows if r["run_id"] == run_id]
        elif norm.startswith("SELECT run_id, kind, door"):
            matched = []
            for r in pg.rows:
                whole = _reads_whole(r, params)
                if not (whole or (params["key"] is None and r["preset_name"] in params["presets"])):
                    continue
                if not (
                    (params["preset"] is None or r["preset_name"] == params["preset"])
                    and (params["version"] is None or (whole and r["preset_version"] == params["version"]))
                    and (params["f_principal"] is None or (whole and r["principal"] == params["f_principal"]))
                    and (params["session"] is None or (whole and r["session_id"] == params["session"]))
                    and (params["interaction"] is None or (whole and r["interaction_id"] == params["interaction"]))
                    and (params["outcome"] is None or r["outcome"] == params["outcome"])
                    and (params["t0"] is None or r["started_at"] >= params["t0"])
                    and (params["t1"] is None or r["started_at"] <= params["t1"])
                    and (
                        params["after_started"] is None
                        or (r["started_at"], r["order_key"]) < (params["after_started"], params["after_key"])
                    )
                ):
                    continue
                matched.append((r, whole))
            matched.sort(key=lambda pair: (pair[0]["started_at"], pair[0]["order_key"]), reverse=True)
            window = matched[: params["limit"]]
            self._all = [(*(r[column] for column in _COLUMNS), whole) for r, whole in window]
        elif norm.startswith("SELECT 1 FROM run_index WHERE trace_id ="):
            hit = any(r["trace_id"] == params["trace_id"] and _reads_whole(r, params) for r in pg.rows)
            self._all = [(1,)] if hit else []
        elif norm.startswith("DELETE FROM run_index WHERE started_at <"):
            (cutoff,) = params
            keep = [r for r in pg.rows if not (r["started_at"] < cutoff)]
            self.rowcount = len(pg.rows) - len(keep)
            pg.rows = keep
            kept = {r["run_id"] for r in keep}
            pg.calls = [(run_id, entry) for run_id, entry in pg.calls if run_id in kept]
        else:
            raise AssertionError(f"unhandled SQL in fake: {norm!r}")
        return self

    async def fetchall(self) -> list:
        return self._all

    async def fetchone(self) -> Any:
        return self._all[0] if self._all else None


class _FakeConn:
    def __init__(self, pg: FakeRunIndexPg) -> None:
        self._pg = pg

    async def __aenter__(self) -> _FakeConn:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    autocommit = False

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        before = copy.deepcopy((self._pg.rows, self._pg.calls))
        try:
            yield
        except BaseException:
            self._pg.rows, self._pg.calls = before
            raise

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._pg)


class FakeRunIndexPg:
    """In-memory stand-in for the ``run_index`` table and its ``run_calls``, each entry beside its run's id."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.calls: list[tuple[str, Any]] = []
        self.executed: list[str] = []

    def connection(self) -> _FakeConn:
        return _FakeConn(self)


def serve_fake_run_index_pg(monkeypatch: pytest.MonkeyPatch) -> FakeRunIndexPg:
    """A fresh ``FakeRunIndexPg`` served as the runs index's tables, the default database turned on."""
    turn_default_database_on(monkeypatch)
    fake = FakeRunIndexPg()
    serve_skeleton_pg(monkeypatch, fake, *RUN_INDEX_TABLES)
    return fake


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> FakeRunIndexPg:
    return serve_fake_run_index_pg(monkeypatch)
