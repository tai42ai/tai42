"""A REAL Postgres exercise of the runs-index store: the ``run_index_outcome_check``
CHECK constraint and the ``run_id`` primary key as the durable authority, the two
``COALESCE`` write rules under genuine SQL NULL semantics (``trace_id`` backfills a NULL
and keeps a captured id; ``interaction_id`` is first-set-wins), the inclusive
``timestamptz`` range filters with real tz-aware bounds, the deterministic newest-first
paging with the ``run_id`` tiebreak on equal ``started_at``, the reader's scope and its
whole-or-facts read in the one list statement, the trace read through its row, the
``run_index_kind_check`` CHECK, the read of one run's row by its id, the prune-by-cutoff, and
a usage's figures added to a row's under SQL NULL semantics, and the ``run_calls`` rows of a
run's nested calls: their order, their column's limits and their removal with the run — SQL
behavior a fake only approximates.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a
live Postgres. Selected without them, the tests fail."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from mcp.types import CallToolResult, JSONRPCMessage, JSONRPCResponse
from psycopg import DataError
from psycopg.errors import CheckViolation, UniqueViolation
from tai42_contract.agent_kinds import BridgeCallResult
from tai42_contract.monitoring import TokenUsage
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.error_text import error_text
from tests._store_sql import execute_store_sql, fetch_store_value

from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.operations import runs as run_operations
from tai42_skeleton.operations.adapter import _render_envelope
from tai42_skeleton.runs.models import RunIndexCursor, RunIndexFilter, RunScope
from tai42_skeleton.runs.nested_calls import recorded_result
from tai42_skeleton.runs.recorded_values import RowJson
from tai42_skeleton.runs.store import PostgresRunIndexStore
from tai42_skeleton.sessions.actor.bridge import BridgeCallMade, end_bridge_call

from .._env_gated_tiers import require_real_pg
from .._nested_values import nested_dict, nested_list
from .._platform_chains import apply_platform_chains
from .._refused_characters import refused_characters

pytestmark = pytest.mark.integration

_BASE = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def _iso(offset_seconds: int) -> str:
    return (_BASE + timedelta(seconds=offset_seconds)).isoformat()


@pytest.fixture
async def store() -> AsyncIterator[tuple[PostgresRunIndexStore, str]]:
    require_real_pg("the CHECK constraint + COALESCE + timestamptz semantics")
    reset_all_settings()
    await apply_platform_chains()
    token = f"it-{uuid.uuid4().hex[:12]}"
    await execute_store_sql("DELETE FROM run_index WHERE preset_name = %s", (token,))
    yield PostgresRunIndexStore(), token
    await execute_store_sql("DELETE FROM run_index WHERE preset_name = %s", (token,))


_EVERY = RunScope(every_row=True)


async def _start(store: PostgresRunIndexStore, token: str, run_id: str, **kw) -> None:
    await store.insert_start(
        run_id,
        kind=kw.get("kind", "tool"),
        door=kw.get("door", "mcp"),
        principal=kw.get("principal"),
        key=kw.get("key"),
        tool_name=token,
        preset_name=token,
        preset_version=kw.get("version", 1),
        trace_id=kw.get("trace_id"),
        interaction_id=kw.get("interaction"),
        started_at=kw.get("started_at", _iso(0)),
        session_id=kw.get("session_id"),
    )


async def _rows(s: PostgresRunIndexStore, filter_: RunIndexFilter, *, limit: int = 10):
    return [scoped.row for scoped in (await s.list(_EVERY, filter_, limit=limit)).rows]


async def test_outcome_check_constraint_rejects_unknown_state(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    await _start(s, token, f"{token}-r1")
    # The closed outcome vocabulary is enforced by the real ``run_index_outcome_check``
    # CHECK — an out-of-vocabulary terminal write is rejected by the database, not by any
    # in-process guard.
    with pytest.raises(CheckViolation):
        await s.update_outcome(f"{token}-r1", "finished", _iso(1))  # pyright: ignore[reportArgumentType] - the outcome outside the vocabulary is what the database refuses


async def test_run_id_primary_key_rejects_duplicate_start(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    await _start(s, token, f"{token}-r1")
    # Each dispatch mints a fresh id; a re-insert is a loud duplicate against the real
    # ``run_id`` primary key.
    with pytest.raises(UniqueViolation):
        await _start(s, token, f"{token}-r1")


async def test_coalesce_trace_backfill_keeps_captured_id(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    run = f"{token}-r1"
    await _start(s, token, run, trace_id=None)
    # ``trace_id = COALESCE(%s, trace_id)`` fills a NULL on the terminal write …
    await s.update_outcome(run, "success", _iso(1), trace_id="trace-A")
    [row] = await _rows(s, RunIndexFilter(preset=token))
    assert row.trace_id == "trace-A"
    assert row.outcome == "success"
    # … and a later NULL sample never clobbers the captured id.
    await s.update_outcome(run, "success", _iso(2), trace_id=None)
    [row] = await _rows(s, RunIndexFilter(preset=token))
    assert row.trace_id == "trace-A"


async def test_coalesce_interaction_is_first_set_wins(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    # A resume row captures its ORIGIN id at START; ``interaction_id =
    # COALESCE(interaction_id, %s)`` keeps it even when the body parks again with a new id.
    origin = f"{token}-origin"
    await _start(s, token, f"{token}-resume", interaction=origin)
    await s.update_outcome(f"{token}-resume", "parked", _iso(1), interaction_id=f"{token}-second-park")
    # A plain run captures NULL at START; the park's terminal write fills it.
    await _start(s, token, f"{token}-plain", interaction=None)
    await s.update_outcome(f"{token}-plain", "parked", _iso(1), interaction_id=f"{token}-park-id")

    rows = {r.run_id: r for r in await _rows(s, RunIndexFilter(preset=token))}
    assert rows[f"{token}-resume"].interaction_id == origin
    assert rows[f"{token}-plain"].interaction_id == f"{token}-park-id"


async def test_coalesce_interaction_keeps_the_start_value_on_a_parked_write_with_no_id(
    store: tuple[PostgresRunIndexStore, str],
) -> None:
    s, token = store
    # A ``parked`` terminal write carrying no id keeps whatever START recorded: the resume origin
    # of a continuation fire, else NULL.
    origin = f"{token}-origin"
    await _start(s, token, f"{token}-buffered-resume", interaction=origin)
    await s.update_outcome(f"{token}-buffered-resume", "parked", _iso(1), interaction_id=None)
    await _start(s, token, f"{token}-buffered-plain", interaction=None)
    await s.update_outcome(f"{token}-buffered-plain", "parked", _iso(1), interaction_id=None)

    rows = {r.run_id: r for r in await _rows(s, RunIndexFilter(preset=token))}
    assert (rows[f"{token}-buffered-resume"].outcome, rows[f"{token}-buffered-resume"].interaction_id) == (
        "parked",
        origin,
    )
    assert (rows[f"{token}-buffered-plain"].outcome, rows[f"{token}-buffered-plain"].interaction_id) == ("parked", None)


async def test_timestamptz_range_filter_is_inclusive(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    for i in range(5):
        await _start(s, token, f"{token}-r{i}", started_at=_iso(i * 10))
    # An inclusive ``started_at`` range over the real ``timestamptz`` column: both bounds
    # land on a row, so the window [t=10, t=30] selects exactly r1, r2, r3.
    rows = await _rows(
        s, RunIndexFilter(preset=token, t0=_BASE + timedelta(seconds=10), t1=_BASE + timedelta(seconds=30))
    )
    assert [r.run_id for r in rows] == [f"{token}-r3", f"{token}-r2", f"{token}-r1"]


async def test_cursor_walked_pages_list_rows_sharing_a_start_once_each(
    store: tuple[PostgresRunIndexStore, str],
) -> None:
    s, token = store
    for name in ("a", "b", "c"):
        await _start(s, token, f"{token}-{name}", started_at=_iso(0))
    seen: list[str] = []
    page = await s.list(_EVERY, RunIndexFilter(preset=token), limit=1)
    seen.extend(r.row.run_id for r in page.rows)
    while page.next is not None:
        page = await s.list(_EVERY, RunIndexFilter(preset=token), limit=1, after=page.next)
        seen.extend(r.row.run_id for r in page.rows)
    assert sorted(seen) == [f"{token}-a", f"{token}-b", f"{token}-c"]


async def test_a_boundary_row_with_microseconds_round_trips_through_its_cursor(
    store: tuple[PostgresRunIndexStore, str],
) -> None:
    s, token = store
    instant = _BASE + timedelta(seconds=5, microseconds=123457)
    await _start(s, token, f"{token}-older", started_at=(instant - timedelta(microseconds=1)).isoformat())
    await _start(s, token, f"{token}-edge", started_at=instant.isoformat())
    await _start(s, token, f"{token}-twin", started_at=instant.isoformat())
    first = await s.list(_EVERY, RunIndexFilter(preset=token), limit=1)
    assert first.next is not None
    token_cursor = RunIndexCursor.from_token(first.next.to_token())
    assert token_cursor.started_at == instant
    second = await s.list(_EVERY, RunIndexFilter(preset=token), limit=2, after=token_cursor)
    listed = [r.row.run_id for r in first.rows + second.rows]
    assert sorted(listed[:2]) == [f"{token}-edge", f"{token}-twin"]
    assert listed[2] == f"{token}-older"


async def test_a_row_written_ahead_between_pages_repeats_no_row_and_skips_none(
    store: tuple[PostgresRunIndexStore, str],
) -> None:
    s, token = store
    for i in range(4):
        await _start(s, token, f"{token}-r{i}", started_at=_iso(i))
    first = await s.list(_EVERY, RunIndexFilter(preset=token), limit=2)
    await _start(s, token, f"{token}-newer", started_at=_iso(10))
    second = await s.list(_EVERY, RunIndexFilter(preset=token), limit=2, after=first.next)
    assert [r.row.run_id for r in first.rows] == [f"{token}-r3", f"{token}-r2"]
    assert [r.row.run_id for r in second.rows] == [f"{token}-r1", f"{token}-r0"]
    assert second.next is None


async def test_prune_deletes_strictly_before_cutoff(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    for i in range(4):
        await _start(s, token, f"{token}-r{i}", started_at=_iso(i * 10))
    # ``started_at < cutoff`` is a STRICT real timestamptz comparison: a row exactly on the
    # cutoff survives, everything earlier is deleted, and the rowcount is returned.
    deleted = await s.prune(_BASE + timedelta(seconds=20))
    assert deleted == 2
    remaining = sorted(r.run_id for r in await _rows(s, RunIndexFilter(preset=token)))
    assert remaining == [f"{token}-r2", f"{token}-r3"]


async def test_prune_keeps_the_rows_of_a_session_that_exists(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    living, removed = f"{token}-living", f"{token}-removed"
    await execute_store_sql(
        "INSERT INTO sessions (id, owner, agent, agent_version, kind, state, keep_running, sandbox_profile,"
        " network, idle_seconds, expires_at, expiry_cause)"
        " VALUES (%s, 'alice', 'assistant', 1, 'chat', 'idle', false, 'default',"
        " 'none', 60, now() + interval '1 day', 'lifetime')",
        (living,),
    )
    try:
        await _start(s, token, f"{token}-turn-living", kind="turn", session_id=living, started_at=_iso(0))
        await _start(s, token, f"{token}-turn-removed", kind="turn", session_id=removed, started_at=_iso(0))
        await _start(s, token, f"{token}-tool", started_at=_iso(0))
        await s.prune(_BASE + timedelta(seconds=10))
        remaining = [r.run_id for r in await _rows(s, RunIndexFilter(preset=token))]
        assert remaining == [f"{token}-turn-living"]
    finally:
        await execute_store_sql("DELETE FROM sessions WHERE id = %s", (living,))


async def test_resumed_interactions_jsonb_round_trips(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    run = f"{token}-r1"
    await _start(s, token, run)
    # The START row defaults the real JSONB column to `[]`.
    [row] = await _rows(s, RunIndexFilter(preset=token))
    assert row.resumed_interactions == []
    # The terminal write persists the collected list into the JSONB column and it reads
    # back as a parsed Python list.
    await s.update_outcome(run, "success", _iso(1), resumed_interactions=[f"{token}-i1", f"{token}-i2"])
    [row] = await _rows(s, RunIndexFilter(preset=token))
    assert row.resumed_interactions == [f"{token}-i1", f"{token}-i2"]
    # A later terminal write with no list (None arg) keeps the stored list through COALESCE —
    # the NOT NULL column is never nulled.
    await s.update_outcome(run, "success", _iso(2))
    [row] = await _rows(s, RunIndexFilter(preset=token))
    assert row.resumed_interactions == [f"{token}-i1", f"{token}-i2"]


async def test_started_at_renders_iso_from_real_timestamptz(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    run = f"{token}-r1"
    await _start(s, token, run, started_at=_iso(0))
    [row] = await _rows(s, RunIndexFilter(preset=token))
    # The DB stores a ``timestamptz``; the store renders it back through ``.isoformat()`` and
    # the round-tripped instant equals the one written (ended_at NULL while running).
    assert row.ended_at is None
    assert datetime.fromisoformat(row.started_at) == _BASE


async def test_kind_check_constraint_rejects_an_unknown_run_kind(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    with pytest.raises(CheckViolation):
        await _start(s, token, f"{token}-r1", kind="job")


async def test_the_list_statement_reads_under_the_readers_scope(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    await _start(s, token, f"{token}-alice", principal=f"{token}-alice", key=f"{token}-k", trace_id=f"{token}-t")
    await _start(s, token, f"{token}-bob", principal=f"{token}-bob", started_at=_iso(1))
    only_own = RunScope(principal=f"{token}-alice")
    through_preset = RunScope(principal=f"{token}-carol", presets=(token,))
    restricted = RunScope(key=f"{token}-k", presets=(token,))
    filter_ = RunIndexFilter(preset=token)
    assert [(r.row.run_id, r.whole) for r in (await s.list(only_own, filter_, limit=10)).rows] == [
        (f"{token}-alice", True)
    ]
    assert {(r.row.run_id, r.whole) for r in (await s.list(through_preset, filter_, limit=10)).rows} == {
        (f"{token}-alice", False),
        (f"{token}-bob", False),
    }
    assert [(r.row.run_id, r.whole) for r in (await s.list(restricted, filter_, limit=10)).rows] == [
        (f"{token}-alice", True)
    ]
    # A filter on the principal matches only the rows the reader reads whole.
    by_alice = RunIndexFilter(preset=token, principal=f"{token}-alice")
    assert (await s.list(through_preset, by_alice, limit=10)).rows == []
    assert await s.reads_trace(only_own, f"{token}-t") is True
    assert await s.reads_trace(restricted, f"{token}-t") is True
    assert await s.reads_trace(through_preset, f"{token}-t") is False


async def test_attempts_jsonb_round_trips(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    run = f"{token}-r1"
    await _start(s, token, run)
    attempts = [{"attempt": 1, "outcome": "error", "error_kind": "transient", "retried": True}]
    await s.update_outcome(run, "success", _iso(1), attempts=attempts)
    [row] = await _rows(s, RunIndexFilter(preset=token))
    assert row.attempts == attempts


async def test_the_usage_figures_round_trip(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    run = f"{token}-r1"
    await _start(s, token, run)
    await s.update_outcome(run, "success", _iso(1), usage=TokenUsage(input_tokens=40, output_tokens=9, cost_usd=0.5))
    [row] = await _rows(s, RunIndexFilter(preset=token))
    assert (row.input_tokens, row.output_tokens, row.cost_usd) == (40, 9, 0.5)


@asynccontextmanager
async def _transaction() -> AsyncIterator[Any]:
    """A connection in a transaction of its own."""
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.transaction(),
    ):
        yield conn


async def _appended(s: PostgresRunIndexStore, run_id: str, entry: dict[str, Any]) -> None:
    """Append the one ``entry`` to run ``run_id``'s ``calls`` in a transaction of its own."""
    async with _transaction() as conn:
        await s.append_calls_in(conn, run_id, [entry])


async def _usage_added(s: PostgresRunIndexStore, run_id: str, usage: TokenUsage) -> None:
    """Add ``usage`` to run ``run_id``'s figures in a transaction of its own."""
    async with _transaction() as conn:
        await s.add_usage_in(conn, run_id, usage)


async def test_a_call_entry_is_appended_before_and_after_the_terminal_write(
    store: tuple[PostgresRunIndexStore, str],
) -> None:
    s, token = store
    run = f"{token}-r1"
    await _start(s, token, run)
    await _appended(s, run, {"call_id": "c-1", "ok": True})
    await s.update_outcome(run, "success", _iso(1))
    await _appended(s, run, {"call_id": "c-2", "ok": False})
    row = await s.get(run)
    assert row is not None
    assert row.calls == [{"call_id": "c-1", "ok": True}, {"call_id": "c-2", "ok": False}]
    with pytest.raises(LookupError, match=f"^run {token}-unknown is not in the runs index$"):
        await _appended(s, f"{token}-unknown", {"call_id": "c-3"})


async def test_the_terminal_write_sets_the_calls_and_keeps_those_appended_where_it_carries_none(
    store: tuple[PostgresRunIndexStore, str],
) -> None:
    s, token = store
    written, appended = [{"call_id": None, "ok": True}], {"call_id": "c-1", "ok": True}
    for run in (f"{token}-written", f"{token}-appended"):
        await _start(s, token, run)
    await s.update_outcome(f"{token}-written", "success", _iso(1), calls=written)
    await _appended(s, f"{token}-appended", appended)
    await s.update_outcome(f"{token}-appended", "success", _iso(1))
    rows = {row.run_id: row.calls for row in await _rows(s, RunIndexFilter(preset=token))}
    assert rows == {f"{token}-written": written, f"{token}-appended": [appended]}


async def test_the_terminal_write_sets_the_error_s_text(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    await _start(s, token, f"{token}-failed")
    await _start(s, token, f"{token}-fine")
    await s.update_outcome(f"{token}-failed", "error", _iso(1), error="it broke")
    await s.update_outcome(f"{token}-fine", "success", _iso(1))
    rows = {row.run_id: row.error for row in await _rows(s, RunIndexFilter(preset=token))}
    assert rows == {f"{token}-failed": "it broke", f"{token}-fine": None}


@refused_characters
async def test_an_error_text_the_column_refuses_is_held_with_those_characters_replaced(
    store: tuple[PostgresRunIndexStore, str], text: str, held: str
) -> None:
    s, token = store
    run = f"{token}-r1"
    await _start(s, token, run)
    with pytest.raises((DataError, UnicodeEncodeError)):
        await s.update_outcome(run, "error", _iso(1), error=text)
    await s.update_outcome(run, "error", _iso(1), error=error_text(ValueError(text)))
    row = await s.get(run)
    assert row is not None
    assert (row.outcome, row.error) == ("error", held)


async def test_entries_appended_in_several_writes_read_back_in_order_on_each_run_s_own_row(
    store: tuple[PostgresRunIndexStore, str],
) -> None:
    s, token = store
    one, other = f"{token}-one", f"{token}-other"
    for run in (one, other):
        await _start(s, token, run)
    async with _transaction() as conn:
        await s.append_calls_in(conn, one, [{"call_id": "c-9"}, {"call_id": "c-1"}])
    await _appended(s, other, {"call_id": "o-1"})
    await _appended(s, one, {"call_id": "c-5"})
    await s.update_outcome(one, "success", _iso(1), calls=[{"call_id": "c-3"}, {"call_id": "c-2"}])
    held = {one: ["c-9", "c-1", "c-5", "c-3", "c-2"], other: ["o-1"]}
    listed = await _rows(s, RunIndexFilter(preset=token))
    assert {row.run_id: [entry["call_id"] for entry in row.calls] for row in listed} == held
    row = await s.get(one)
    assert row is not None
    assert [entry["call_id"] for entry in row.calls] == held[one]


async def test_a_pruned_run_leaves_no_entry(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    pruned, kept = f"{token}-pruned", f"{token}-kept"
    for run, at in ((pruned, 0), (kept, 20)):
        await _start(s, token, run, started_at=_iso(at))
        await _appended(s, run, {"call_id": run})
    await s.prune(_BASE + timedelta(seconds=10))
    count = "SELECT count(*) FROM run_calls WHERE run_id = %s"
    assert [await fetch_store_value(count, (run,)) for run in (pruned, kept)] == [0, 1]


async def test_entries_that_together_pass_the_size_of_one_jsonb_value_are_all_written_and_the_run_ends(
    store: tuple[PostgresRunIndexStore, str],
) -> None:
    s, token = store
    run = f"{token}-r1"
    await _start(s, token, run)
    size = 90_000_000
    result = RowJson(b'"%s"' % (b"x" * size))
    await s.update_outcome(run, "success", _iso(1), calls=[{"result": result}] * 3)
    assert await fetch_store_value("SELECT outcome FROM run_index WHERE run_id = %s", (run,)) == "success"
    held = "SELECT array_agg(length(entry->>'result')) FROM run_calls WHERE run_id = %s"
    assert await fetch_store_value(held, (run,)) == [size] * 3


async def test_a_call_s_result_holding_a_nul_reads_back_as_it_was(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    run = f"{token}-r1"
    await _start(s, token, run)
    await s.update_outcome(run, "success", _iso(1), calls=[recorded_result("echo", "cut\x00off")])
    row = await s.get(run)
    assert row is not None
    assert row.calls == [{"ok": True, "result": "cut\x00off"}]


@pytest.mark.parametrize(
    "payload",
    ["lone \ud83d", float("nan"), {"n": 10**4400}, {"n": 10**140_000}],
    ids=["surrogate", "nan", "4401 digits", "140001 digits"],
)
async def test_a_call_whose_result_no_reader_takes_leaves_the_row_s_terminal_written(
    store: tuple[PostgresRunIndexStore, str], payload: Any
) -> None:
    s, token = store
    run = f"{token}-r1"
    await _start(s, token, run)
    with pytest.raises(ValueError):  # noqa: PT011 - the text is the encoder's own and differs by the payload
        await s.update_outcome(run, "success", _iso(1), calls=[{"ok": True, "result": payload}])
    recorded = recorded_result("echo", payload)
    await s.update_outcome(run, "success", _iso(1), calls=[recorded])
    row = await s.get(run)
    assert row is not None
    assert (row.outcome, row.calls) == ("success", [{"ok": True}])
    assert [listed.calls for listed in await _rows(s, RunIndexFilter(preset=token))] == [[{"ok": True}]]


async def _nested_call_s_entry(result: Any) -> dict[str, Any]:
    return recorded_result("echo", result)


async def _session_call_s_entry(result: Any) -> dict[str, Any]:
    written: list[dict[str, Any]] = []

    async def write_end(_data: dict[str, Any], entries: list[dict[str, Any]]) -> None:
        written.extend(entries)

    made = BridgeCallMade(call_id="c-1", name="echo", arguments_digest=None)
    await end_bridge_call(write_end, made, BridgeCallResult(ok=True, result=result))
    [entry] = written
    return entry


@pytest.fixture
def every_row_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scope() -> RunScope:
        return _EVERY

    monkeypatch.setattr(run_operations, "_list_scope", scope)


@pytest.mark.usefixtures("every_row_read")
@pytest.mark.parametrize("entry_of", [_nested_call_s_entry, _session_call_s_entry], ids=["nested", "session"])
@pytest.mark.parametrize("nested", [nested_list, nested_dict])
@pytest.mark.parametrize(("levels", "kept"), [(180, True), (249, False)])
async def test_a_call_s_result_is_kept_to_the_depth_its_list_s_page_carries_on_every_door(
    store: tuple[PostgresRunIndexStore, str], entry_of: Any, nested: Any, levels: int, kept: bool
) -> None:
    s, token = store
    run = f"{token}-r1"
    await _start(s, token, run)
    result = nested(levels)
    await s.update_outcome(run, "success", _iso(1), calls=[await entry_of(result)])

    page = await run_operations.list_runs(token, None, None, None, None, None, None, None, None)
    [listed] = json.loads(_render_envelope(page))["data"]["items"]
    [call] = listed["calls"]
    assert (listed["outcome"], call["ok"]) == ("success", True)
    assert call.get("result", "left out") == (result if kept else "left out")
    answered = CallToolResult(content=[], structuredContent=page).model_dump(by_alias=True, mode="json")
    message = JSONRPCMessage(JSONRPCResponse(jsonrpc="2.0", id=1, result=answered)).model_dump_json(by_alias=True)
    parsed = JSONRPCMessage.model_validate_json(message).root
    assert isinstance(parsed, JSONRPCResponse)
    assert parsed.result == answered


async def test_a_usage_is_added_to_the_figures_before_and_after_the_terminal_write(
    store: tuple[PostgresRunIndexStore, str],
) -> None:
    s, token = store
    run = f"{token}-r1"
    await _start(s, token, run)
    await _usage_added(s, run, TokenUsage(input_tokens=1, output_tokens=2, cost_usd=0.5))
    await s.update_outcome(run, "success", _iso(1), usage=TokenUsage(input_tokens=3, output_tokens=5, cost_usd=0.25))
    await _usage_added(s, run, TokenUsage(input_tokens=10, output_tokens=20))
    row = await s.get(run)
    assert row is not None
    assert (row.input_tokens, row.output_tokens, row.cost_usd) == (14, 27, 0.75)
    with pytest.raises(LookupError, match=f"^run {token}-unknown is not in the runs index$"):
        await _usage_added(s, f"{token}-unknown", TokenUsage(input_tokens=1))


async def test_a_figure_no_usage_reported_stays_null(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    run = f"{token}-r1"
    await _start(s, token, run)
    await s.update_outcome(run, "success", _iso(1), usage=TokenUsage(input_tokens=3))
    await _usage_added(s, run, TokenUsage(output_tokens=2))
    row = await s.get(run)
    assert row is not None
    assert (row.input_tokens, row.output_tokens, row.cost_usd) == (3, 2, None)


async def test_a_terminal_write_of_a_run_the_index_does_not_hold_is_refused(
    store: tuple[PostgresRunIndexStore, str],
) -> None:
    s, token = store
    with pytest.raises(LookupError, match=f"^run {token}-unknown is not in the runs index$"):
        await s.update_outcome(f"{token}-unknown", "aborted", _iso(1))


async def test_a_run_s_row_is_read_by_its_id(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    await _start(s, token, f"{token}-a", principal="alice", key="k-alice")
    row = await s.get(f"{token}-a")
    assert row is not None
    assert (row.run_id, row.principal, row.key, row.preset_name) == (f"{token}-a", "alice", "k-alice", token)
    assert await s.get(f"{token}-unknown") is None


async def test_a_session_s_usage_is_null_per_figure_where_no_turn_row_holds_one(
    store: tuple[PostgresRunIndexStore, str],
) -> None:
    s, token = store
    assert await s.session_usage(token, key=None) == (0, None, None, None)
    await _start(s, token, f"{token}-t1", kind="turn", session_id=token)
    await s.update_outcome(f"{token}-t1", "success", _iso(1))
    assert await s.session_usage(token, key=None) == (1, None, None, None)
    await _start(s, token, f"{token}-t2", kind="turn", session_id=token)
    await s.update_outcome(f"{token}-t2", "success", _iso(2), usage=TokenUsage(input_tokens=3))
    assert await s.session_usage(token, key=None) == (2, 3, None, None)


async def test_a_session_s_usage_sums_the_values_its_turn_rows_hold(store: tuple[PostgresRunIndexStore, str]) -> None:
    s, token = store
    await _start(s, token, f"{token}-t1", kind="turn", session_id=token, key="k-a")
    await s.update_outcome(f"{token}-t1", "success", _iso(1))
    await _start(s, token, f"{token}-t2", kind="turn", session_id=token, key="k-b")
    await s.update_outcome(
        f"{token}-t2", "success", _iso(2), usage=TokenUsage(input_tokens=3, output_tokens=5, cost_usd=0.25)
    )
    await _start(s, token, f"{token}-t3", kind="turn", session_id=token, key="k-b")
    await s.update_outcome(
        f"{token}-t3", "success", _iso(3), usage=TokenUsage(input_tokens=1, output_tokens=2, cost_usd=0.5)
    )
    assert await s.session_usage(token, key=None) == (3, 4, 7, 0.75)
    assert await s.session_usage(token, key="k-a") == (1, None, None, None)
    assert await s.session_usage(token, key="k-b") == (2, 4, 7, 0.75)
