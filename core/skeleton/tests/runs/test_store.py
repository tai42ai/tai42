"""``PostgresRunIndexStore`` semantics over the fake Postgres.

Exercises the flat runs-index store: the start/terminal write pair, the trace-id
backfill (COALESCE keeps a captured id, fills a NULL), the lifecycle-correlation
``interaction_id`` (first-set wins: a resume origin captured at START survives a
later park id; a NULL is filled by the park's terminal write), the
``resumed_interactions`` list (default ``[]`` at START, the collected list at the
terminal write, the NOT NULL column never nulled), the duplicate-``run_id`` guard, the
filtered + paged list (newest-first, every filter dimension, and the time range), the
prune-by-cutoff, and the read of one run's row by its id.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from psycopg.errors import UniqueViolation
from tai42_contract.monitoring import TokenUsage

from tai42_skeleton.runs.models import RunIndexCursor, RunIndexFilter, RunScope
from tai42_skeleton.runs.store import PostgresRunIndexStore

_BASE = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def store() -> PostgresRunIndexStore:
    return PostgresRunIndexStore()


def _iso(offset_seconds: int) -> str:
    return (_BASE + timedelta(seconds=offset_seconds)).isoformat()


_EVERY = RunScope(every_row=True)


async def _seed(
    store,
    pg,
    run_id,
    *,
    preset: str | None = "wx",
    version: int | None = 1,
    principal: str | None = None,
    key: str | None = None,
    trace: str | None = None,
    interaction: str | None = None,
    at: int = 0,
):
    await store.insert_start(
        run_id,
        kind="tool",
        door="mcp",
        principal=principal,
        key=key,
        tool_name=preset or "greet",
        preset_name=preset,
        preset_version=version,
        trace_id=trace,
        interaction_id=interaction,
        started_at=_iso(at),
    )


async def _page(store, scope=_EVERY, filter_=None, *, limit=10, after=None):
    return await store.list(scope, filter_ or RunIndexFilter(), limit=limit, after=after)


async def _rows(store, scope=_EVERY, filter_=None, *, limit=10, after=None):
    return [scoped.row for scoped in (await _page(store, scope, filter_, limit=limit, after=after)).rows]


async def test_start_then_terminal_round_trip(pg, store):
    await store.insert_start(
        "r1",
        kind="model-call",
        door="api:tools",
        principal="person-1",
        key="k-1",
        tool_name="weather",
        preset_name="weather",
        preset_version=3,
        trace_id=None,
        interaction_id=None,
        started_at=_iso(0),
    )
    # The START row is enumerable immediately: running, no ended_at.
    [row] = await _rows(store)
    assert (row.run_id, row.tool_name, row.preset_name, row.preset_version) == ("r1", "weather", "weather", 3)
    assert (row.kind, row.door, row.principal, row.key) == ("model-call", "api:tools", "person-1", "k-1")
    assert (row.session_id, row.turn, row.cost_usd) == (None, None, None)
    assert (row.attempts, row.calls, row.connections) == ([], [], [])
    assert row.outcome == "running"
    assert row.ended_at is None
    assert row.trace_id is None
    assert row.interaction_id is None

    await store.update_outcome("r1", "success", _iso(2), trace_id="trace-abc")
    [row] = await _rows(store)
    assert row.outcome == "success"
    assert row.ended_at == _iso(2)
    assert row.trace_id == "trace-abc"


async def test_trace_id_captured_at_start_is_not_clobbered_by_null_backfill(pg, store):
    await _seed(store, pg, "r1", trace="trace-start")
    # A terminal write with no trace id must NOT null out the id captured at start.
    await store.update_outcome("r1", "success", _iso(1), trace_id=None)
    [row] = await _rows(store)
    assert row.trace_id == "trace-start"


async def test_park_terminal_write_fills_a_null_interaction_id(pg, store):
    # A fresh dispatch that parks: NULL at START, the sentinel's id lands terminally.
    await _seed(store, pg, "r1")
    await store.update_outcome("r1", "parked", _iso(1), interaction_id="i-1")
    [row] = await _rows(store)
    assert row.interaction_id == "i-1"


async def test_resume_origin_captured_at_start_wins_over_a_later_park(pg, store):
    # First-set wins: a resume dispatch that parks AGAIN keeps its ORIGIN id — the
    # column links each park with its direct resume, never rewritten mid-lifecycle.
    await _seed(store, pg, "r2", interaction="i-origin")
    await store.update_outcome("r2", "parked", _iso(1), interaction_id="i-second-park")
    [row] = await _rows(store)
    assert row.interaction_id == "i-origin"


async def test_parked_terminal_write_without_an_id_keeps_the_resume_origin(pg, store):
    # A continuation fire that ends parked with no id of its own (a resume that left sibling asks
    # open) writes ``parked`` with ``interaction_id=None``: the START's origin stays.
    await _seed(store, pg, "r3", interaction="i-origin")
    await store.update_outcome("r3", "parked", _iso(1), interaction_id=None)
    [row] = await _rows(store)
    assert (row.outcome, row.interaction_id) == ("parked", "i-origin")


async def test_parked_terminal_write_without_an_id_leaves_a_fresh_row_null(pg, store):
    await _seed(store, pg, "r4")
    await store.update_outcome("r4", "parked", _iso(1), interaction_id=None)
    [row] = await _rows(store)
    assert (row.outcome, row.interaction_id) == ("parked", None)


async def test_lifecycle_rows_are_joinable_by_one_interaction_query(pg, store):
    # The standard park lifecycle: the parked dispatch's row and the later resume
    # dispatch's row share the interaction id — one equality filter returns both.
    await _seed(store, pg, "parked-run", at=0)
    await store.update_outcome("parked-run", "parked", _iso(1), interaction_id="i-life")
    await _seed(store, pg, "resume-run", interaction="i-life", at=2)
    await store.update_outcome("resume-run", "success", _iso(3))
    await _seed(store, pg, "unrelated", at=4)

    rows = await _rows(store, filter_=RunIndexFilter(interaction="i-life"))
    assert {r.run_id for r in rows} == {"parked-run", "resume-run"}


async def test_resumed_interactions_round_trips(pg, store):
    # The START row defaults the column to `[]`; the terminal write persists the list the
    # run collected, read back as a plain list.
    await _seed(store, pg, "r1")
    [row] = await _rows(store)
    assert row.resumed_interactions == []
    await store.update_outcome("r1", "success", _iso(1), resumed_interactions=["i-a", "i-b"])
    [row] = await _rows(store)
    assert row.resumed_interactions == ["i-a", "i-b"]


async def test_terminal_write_without_resumed_interactions_keeps_the_default(pg, store):
    # A terminal write that passes no list (the arg defaults to None) leaves the START
    # default in place through the COALESCE — the NOT NULL column is never nulled.
    await _seed(store, pg, "r1")
    await store.update_outcome("r1", "success", _iso(1))
    [row] = await _rows(store)
    assert row.resumed_interactions == []


async def test_duplicate_run_id_raises(pg, store):
    await _seed(store, pg, "dup")
    with pytest.raises(UniqueViolation):
        await _seed(store, pg, "dup")


async def test_list_is_newest_first_and_pages_by_cursor(pg, store):
    for i in range(5):
        await _seed(store, pg, f"r{i}", at=i)
    page1 = await _page(store, limit=2)
    page2 = await _page(store, limit=2, after=page1.next)
    page3 = await _page(store, limit=2, after=page2.next)
    assert [s.row.run_id for s in page1.rows] == ["r4", "r3"]
    assert [s.row.run_id for s in page2.rows] == ["r2", "r1"]
    assert [s.row.run_id for s in page3.rows] == ["r0"]
    assert page1.next == RunIndexCursor(
        started_at=datetime.fromisoformat(_iso(3)), order_key=page1.rows[-1].row.order_key
    )
    assert page3.next is None


async def test_a_page_exactly_its_limit_long_with_no_row_past_it_has_no_cursor(pg, store):
    for i in range(2):
        await _seed(store, pg, f"r{i}", at=i)
    page = await _page(store, limit=2)
    assert [s.row.run_id for s in page.rows] == ["r1", "r0"]
    assert page.next is None


async def test_a_row_written_ahead_of_the_listing_between_pages_repeats_no_row_and_skips_none(pg, store):
    for i in range(4):
        await _seed(store, pg, f"r{i}", at=i)
    page1 = await _page(store, limit=2)
    await _seed(store, pg, "newer", at=10)
    page2 = await _page(store, limit=2, after=page1.next)
    assert [s.row.run_id for s in page1.rows] == ["r3", "r2"]
    assert [s.row.run_id for s in page2.rows] == ["r1", "r0"]


async def test_a_row_joining_a_filtered_listing_ahead_between_pages_repeats_no_row_and_skips_none(pg, store):
    for i in range(4):
        await _seed(store, pg, f"r{i}", at=i)
        await store.update_outcome(f"r{i}", "success", _iso(i), trace_id=None)
    await _seed(store, pg, "joins", at=10)
    only_success = RunIndexFilter(outcome="success")
    page1 = await _page(store, filter_=only_success, limit=2)
    await store.update_outcome("joins", "success", _iso(11), trace_id=None)
    page2 = await _page(store, filter_=only_success, limit=2, after=page1.next)
    assert [s.row.run_id for s in page1.rows] == ["r3", "r2"]
    assert [s.row.run_id for s in page2.rows] == ["r1", "r0"]


async def test_list_filters_every_dimension(pg, store):
    await _seed(store, pg, "a", preset="wx", version=1, principal="u1", at=0)
    await _seed(store, pg, "b", preset="wx", version=2, principal="u2", at=1)
    await _seed(store, pg, "c", preset="news", version=1, principal="u1", at=2)
    await store.update_outcome("a", "error", _iso(3), trace_id=None)
    await store.update_outcome("b", "aborted", _iso(4), trace_id=None)

    assert {r.run_id for r in await _rows(store, filter_=RunIndexFilter(preset="wx"))} == {"a", "b"}
    assert {r.run_id for r in await _rows(store, filter_=RunIndexFilter(version=1))} == {"a", "c"}
    assert {r.run_id for r in await _rows(store, filter_=RunIndexFilter(principal="u1"))} == {"a", "c"}
    assert {r.run_id for r in await _rows(store, filter_=RunIndexFilter(outcome="error"))} == {"a"}
    assert {r.run_id for r in await _rows(store, filter_=RunIndexFilter(outcome="aborted"))} == {"b"}
    # Combined filters intersect.
    assert {r.run_id for r in await _rows(store, filter_=RunIndexFilter(preset="wx", principal="u1"))} == {"a"}


async def test_list_time_range_is_inclusive(pg, store):
    for i in range(5):
        await _seed(store, pg, f"r{i}", at=i)
    t0 = _BASE + timedelta(seconds=1)
    t1 = _BASE + timedelta(seconds=3)
    rows = await _rows(store, filter_=RunIndexFilter(t0=t0, t1=t1))
    assert {r.run_id for r in rows} == {"r1", "r2", "r3"}


async def test_prune_deletes_only_rows_before_cutoff(pg, store):
    for i in range(5):
        await _seed(store, pg, f"r{i}", at=i * 10)
    cutoff = _BASE + timedelta(seconds=25)  # keeps r0,r1,r2 (0/10/20)? no — deletes <25
    deleted = await store.prune(cutoff)
    assert deleted == 3  # r0(0), r1(10), r2(20)
    remaining = {r.run_id for r in await _rows(store)}
    assert remaining == {"r3", "r4"}


async def test_the_terminal_write_carries_the_attempts_and_keeps_the_default_without_them(pg, store):
    await _seed(store, pg, "r1")
    await _seed(store, pg, "r2", at=1)
    attempts = [{"attempt": 1, "outcome": "error", "error_kind": "transient", "retried": True}]
    await store.update_outcome("r1", "success", _iso(2), attempts=attempts)
    await store.update_outcome("r2", "success", _iso(3))
    by_id = {r.run_id: r for r in await _rows(store)}
    assert by_id["r1"].attempts == attempts
    assert by_id["r2"].attempts == []


async def test_the_terminal_write_carries_the_error_and_null_without_it(pg, store):
    await _seed(store, pg, "r1")
    await _seed(store, pg, "r2", at=1)
    assert [r.error for r in await _rows(store)] == [None, None]
    await store.update_outcome("r1", "error", _iso(2), error="it broke")
    await store.update_outcome("r2", "success", _iso(3))
    assert {r.run_id: r.error for r in await _rows(store)} == {"r1": "it broke", "r2": None}


async def test_the_terminal_write_carries_the_calls_and_keeps_the_row_s_without_them(pg, store):
    await _seed(store, pg, "r1")
    calls = [{"call_id": None, "name": "echo", "ok": True}]
    await store.update_outcome("r1", "success", _iso(2), calls=calls)
    assert [r.calls for r in await _rows(store)] == [calls]
    await store.update_outcome("r1", "success", _iso(3))
    assert [r.calls for r in await _rows(store)] == [calls]


async def test_the_terminal_write_carries_the_usage_and_none_without_it(pg, store):
    await _seed(store, pg, "r1")
    await _seed(store, pg, "r2", at=1)
    await store.update_outcome("r1", "success", _iso(2), usage=TokenUsage(input_tokens=12, output_tokens=5))
    await store.update_outcome("r2", "success", _iso(3))
    by_id = {r.run_id: r for r in await _rows(store)}
    assert (by_id["r1"].input_tokens, by_id["r1"].output_tokens, by_id["r1"].cost_usd) == (12, 5, None)
    assert (by_id["r2"].input_tokens, by_id["r2"].output_tokens, by_id["r2"].cost_usd) == (None, None, None)


async def _seed_two_principals(store, pg) -> None:
    await _seed(store, pg, "alice-own", preset=None, principal="alice", at=0)
    await _seed(store, pg, "alice-key", preset=None, principal="alice", key="k-alice", at=1)
    await _seed(store, pg, "bob-private", preset=None, principal="bob", at=2)
    await _seed(store, pg, "bob-shared", preset="team", version=4, principal="bob", at=3)
    await _seed(store, pg, "platform-own", preset=None, principal=None, at=4)


async def test_an_unrestricted_reader_reads_its_own_rows_whole_and_a_readable_presets_rows_as_facts(pg, store):
    await _seed_two_principals(store, pg)
    scoped = (await store.list(RunScope(principal="alice", presets=("team",)), RunIndexFilter(), limit=10)).rows
    assert {(s.row.run_id, s.whole) for s in scoped} == {
        ("alice-own", True),
        ("alice-key", True),
        ("bob-shared", False),
    }


async def test_a_restricted_key_reads_its_own_rows_alone(pg, store):
    await _seed_two_principals(store, pg)
    scoped = (await store.list(RunScope(key="k-alice", presets=("team",)), RunIndexFilter(), limit=10)).rows
    assert [(s.row.run_id, s.whole) for s in scoped] == [("alice-key", True)]


async def test_every_row_is_read_whole_under_the_every_row_scope(pg, store):
    await _seed_two_principals(store, pg)
    scoped = (await store.list(_EVERY, RunIndexFilter(), limit=10)).rows
    assert len(scoped) == 5
    assert all(s.whole for s in scoped)


async def test_a_row_with_no_principal_is_read_only_through_its_preset(pg, store):
    await _seed(store, pg, "platform-bare", preset=None, principal=None, at=0)
    await _seed(store, pg, "platform-preset", preset="team", principal=None, at=1)
    scoped = (await store.list(RunScope(principal="alice", presets=("team",)), RunIndexFilter(), limit=10)).rows
    assert [(s.row.run_id, s.whole) for s in scoped] == [("platform-preset", False)]


async def test_a_filter_on_a_field_a_facts_read_withholds_matches_only_the_readers_own_rows(pg, store):
    await _seed_two_principals(store, pg)
    alice = RunScope(principal="alice", presets=("team",))
    # A sharee filtering by another principal gets the empty page, never that principal's rows.
    assert (await store.list(alice, RunIndexFilter(principal="bob"), limit=10)).rows == []
    assert (await store.list(alice, RunIndexFilter(version=4), limit=10)).rows == []
    # The preset is a fact every reader of the row reads.
    assert [s.row.run_id for s in (await _page(store, alice, RunIndexFilter(preset="team"))).rows] == ["bob-shared"]


async def test_a_trace_is_read_through_the_row_naming_it(pg, store):
    await _seed(store, pg, "alice-run", preset="team", principal="alice", key="k-alice", trace="t-alice")
    assert await store.reads_trace(RunScope(principal="alice"), "t-alice") is True
    assert await store.reads_trace(RunScope(key="k-alice"), "t-alice") is True
    assert await store.reads_trace(RunScope(key="k-other"), "t-alice") is False
    # A sharee of the preset reads the row's facts, never its trace.
    assert await store.reads_trace(RunScope(principal="bob", presets=("team",)), "t-alice") is False
    assert await store.reads_trace(_EVERY, "t-alice") is True
    assert await store.reads_trace(_EVERY, "t-unknown") is False


async def test_a_run_s_row_is_read_by_its_id(pg, store):
    await _seed(store, pg, "alice-run", principal="alice", key="k-alice")
    row = await store.get("alice-run")
    assert row is not None
    assert (row.run_id, row.principal, row.key) == ("alice-run", "alice", "k-alice")
    assert await store.get("unknown-run") is None
