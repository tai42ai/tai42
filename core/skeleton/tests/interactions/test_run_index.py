"""The per-run park index and the kill mark: a park joins its run's index, a kill marks the run dead.

The kill reads the index to revoke every park of the run; the mark is what refuses a new park and a
resume of a dead run. The park's add writes the index; a prune, or the clear of what the machinery
owes the park (its continuation-due or kill-due record), leaves it; its TTL outlives every record of
the parks it indexes, and the mark's outlives every kill of the run still owed. A park of the run is
open while its question is pending or its resume, its give-up or its kill is owed.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from fakeredis import aioredis
from tai42_contract.interactions import AnswerFormat, InteractionRequest, InteractionResponse

from tai42_skeleton.interactions import parked_runs
from tai42_skeleton.interactions.store import ContinuationDue, InteractionStore, KillDue
from tai42_skeleton.interactions.store.records import CONTINUATION_DUE_TTL_HORIZONS, KILL_DUE_TTL_HORIZONS
from tai42_skeleton.interactions.store.writes_kills import KILL_ACT_ON_ANY

_RID = "rd-ri"


def _request(store: InteractionStore, iid: str, *, run_delivery_id: str | None = _RID) -> InteractionRequest:
    now = datetime.now(UTC)
    return InteractionRequest(
        interaction_id=iid,
        group_id="gr",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=now + timedelta(hours=1),
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=now + timedelta(hours=1),
        run_delivery_id=run_delivery_id,
    )


async def _add(fake_redis, store: InteractionStore, iid: str, *, run_delivery_id: str | None = _RID) -> None:
    await store.add(
        fake_redis, _request(store, iid, run_delivery_id=run_delivery_id), idle_ttl=100, run_delivery_id=run_delivery_id
    )


_HORIZON = 3600


async def _answer(fake_redis, store: InteractionStore, iid: str) -> None:
    now = datetime.now(UTC)
    assert await store.record_answer(
        fake_redis,
        InteractionResponse(interaction_id=iid, answer="y", answered_by="op", answered_at=now),
        "gr",
        60,
        continuation_horizon=_HORIZON,
        continuation_first_attempt_at_ms=int(now.timestamp() * 1000) + 10_000,
    )


async def _claim_continuation(fake_redis, store: InteractionStore, iid: str, *, days: int = 1) -> ContinuationDue:
    """Claim ``iid``'s continuation-due record ``days`` ahead: each later claim of one record passes a later day."""
    due = await store.claim_continuation_retry(fake_redis, iid, datetime.now(UTC) + timedelta(days=days), 1000, 60_000)
    assert isinstance(due, ContinuationDue)
    return due


async def _claim_kill(fake_redis, store: InteractionStore, iid: str, *, days: int = 1) -> KillDue:
    """Claim ``iid``'s kill-due record ``days`` ahead: each later claim of one record passes a later day."""
    due = await store.claim_kill_retry(fake_redis, iid, datetime.now(UTC) + timedelta(days=days), 1000, 60_000)
    assert isinstance(due, KillDue)
    return due


async def _enqueue_kill(fake_redis, store: InteractionStore, iid: str, *, horizon: int = 250) -> str:
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    result, _due = await store.enqueue_kill(
        fake_redis,
        iid,
        "gr",
        delivery=None,
        run_delivery_id=_RID,
        subjects=None,
        chain_keys=[],
        reason="cancelled",
        horizon=horizon,
        first_attempt_at_ms=now_ms,
        act_on=KILL_ACT_ON_ANY,
        continuation_tool="resume_tool",
    )
    return result


async def test_a_park_joins_its_runs_index_and_the_index_outlives_it(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")
    await _add(fake_redis, store, "b1")

    assert await store.run_members(fake_redis, _RID) == ["a1", "b1"]
    assert await fake_redis.ttl(store.run_parks_key(_RID)) >= await fake_redis.ttl(store.state_key("a1"))


async def test_a_run_less_park_joins_no_run_index(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "s1", run_delivery_id=None)
    assert await store.run_members(fake_redis, _RID) == []


async def test_prune_pending_leaves_the_run_index(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")
    await _add(fake_redis, store, "b1")

    assert await store.prune_pending(fake_redis, "a1", "gr", reason="cancelled") == "pruned"

    assert await store.run_members(fake_redis, _RID) == ["b1"]


async def test_a_killed_park_stays_in_its_runs_index_to_its_clear_and_the_mark_outlives_every_owed_kill(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")
    await _add(fake_redis, store, "b1")
    await _add(fake_redis, store, "c1")
    assert not await store.run_killed(fake_redis, _RID)

    assert await _enqueue_kill(fake_redis, store, "a1", horizon=250) == "pruned"

    assert await store.run_members(fake_redis, _RID) == ["a1", "b1", "c1"]
    assert await store.run_killed(fake_redis, _RID)
    assert await fake_redis.get(store.run_killed_key(_RID)) == "cancelled"
    assert 0 < await fake_redis.ttl(store.run_killed_key(_RID)) <= 500
    assert await fake_redis.ttl(store.run_parks_key(_RID)) >= await fake_redis.ttl(store.kill_due_key("a1"))
    # A second kill of the run keeps the first mark's reason and extends its TTL to its own record's.
    fake_redis.time += 10
    assert await _enqueue_kill(fake_redis, store, "b1", horizon=2500) == "pruned"
    assert await fake_redis.get(store.run_killed_key(_RID)) == "cancelled"
    assert await fake_redis.ttl(store.run_killed_key(_RID)) >= await fake_redis.ttl(store.kill_due_key("b1"))
    assert await fake_redis.ttl(store.run_parks_key(_RID)) >= await fake_redis.ttl(store.kill_due_key("b1"))
    # A smaller kill-due TTL never shortens the index or the mark.
    assert await _enqueue_kill(fake_redis, store, "c1", horizon=25) == "pruned"
    assert await fake_redis.ttl(store.run_killed_key(_RID)) >= await fake_redis.ttl(store.kill_due_key("b1"))
    assert await fake_redis.ttl(store.run_parks_key(_RID)) >= await fake_redis.ttl(store.kill_due_key("b1"))
    assert await store.run_members(fake_redis, _RID) == ["a1", "b1", "c1"]

    await store.clear_kill_due(fake_redis, "a1")
    assert await store.run_members(fake_redis, _RID) == ["b1", "c1"]
    await store.clear_kill_due(fake_redis, "b1")
    await store.clear_kill_due(fake_redis, "c1")
    assert await store.run_members(fake_redis, _RID) == []


async def test_an_answered_park_stays_in_its_runs_index_to_its_clear(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")
    await _answer(fake_redis, store, "a1")

    assert await store.run_members(fake_redis, _RID) == ["a1"]
    assert await fake_redis.ttl(store.continuation_due_key("a1")) == CONTINUATION_DUE_TTL_HORIZONS * _HORIZON
    assert await fake_redis.ttl(store.run_parks_key(_RID)) >= await fake_redis.ttl(store.continuation_due_key("a1"))

    await store.clear_continuation_due(fake_redis, "a1")

    assert await store.run_members(fake_redis, _RID) == []
    assert await fake_redis.hgetall(store.continuation_due_key("a1")) == {}


async def test_a_kill_of_an_answered_park_keeps_it_in_its_runs_index_to_the_kills_clear(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")
    await _answer(fake_redis, store, "a1")

    assert await _enqueue_kill(fake_redis, store, "a1", horizon=25_000) == "answered"

    assert await store.run_members(fake_redis, _RID) == ["a1"]
    assert await store.run_killed(fake_redis, _RID)
    assert await fake_redis.ttl(store.run_parks_key(_RID)) >= await fake_redis.ttl(store.kill_due_key("a1"))
    await store.clear_kill_due(fake_redis, "a1")
    assert await store.run_members(fake_redis, _RID) == []


@pytest.fixture
async def lua_redis() -> AsyncIterator[aioredis.FakeRedis]:
    """An in-process Redis that runs the store's Lua scripts."""
    client = aioredis.FakeRedis(decode_responses=True)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.mark.parametrize("record", ["continuation", "kill"])
async def test_a_clear_on_a_server_with_lua_takes_the_park_out_of_the_run_it_read_off_its_record(lua_redis, record):
    store = InteractionStore("t:")
    record_key, index_key, clear = {
        "continuation": (store.continuation_due_key, store.continuation_due_index_key, store.clear_continuation_due),
        "kill": (store.kill_due_key, store.kill_due_index_key, store.clear_kill_due),
    }[record]
    await lua_redis.hset(record_key("a1"), mapping={"run_delivery_id": _RID, "attempts": "0"})
    await lua_redis.hset(record_key("b1"), mapping={"attempts": "0"})
    await lua_redis.zadd(index_key, {"a1": 1, "b1": 1})
    await lua_redis.sadd(store.run_parks_key(_RID), "a1", "c1")

    await clear(lua_redis, "a1")
    await clear(lua_redis, "b1")
    await clear(lua_redis, "a1")

    assert await lua_redis.exists(record_key("a1"), record_key("b1")) == 0
    assert await lua_redis.zrange(index_key, 0, -1) == []
    assert await lua_redis.smembers(store.run_parks_key(_RID)) == {"c1"}


async def test_a_park_whose_kill_due_record_stands_is_revoked_once(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")
    await _answer(fake_redis, store, "a1")
    assert await _enqueue_kill(fake_redis, store, "a1") == "answered"
    first = await fake_redis.hgetall(store.kill_due_key("a1"))
    await _claim_kill(fake_redis, store, "a1")
    claimed = await fake_redis.hgetall(store.kill_due_key("a1"))
    assert claimed["attempts"] == "1"

    assert await _enqueue_kill(fake_redis, store, "a1") == "gone"

    assert await fake_redis.hgetall(store.kill_due_key("a1")) == claimed
    assert claimed["deadline_ms"] == first["deadline_ms"]


async def test_a_claimed_answer_owes_its_resume_by_one_horizon(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")
    before_ms = int(datetime.now(UTC).timestamp() * 1000)
    await _answer(fake_redis, store, "a1")
    after_ms = int(datetime.now(UTC).timestamp() * 1000)

    due = await _claim_continuation(fake_redis, store, "a1")

    assert before_ms + _HORIZON * 1000 <= due.deadline_ms <= after_ms + _HORIZON * 1000
    assert due.giveup_since is None


async def test_the_giveup_stage_opens_once_with_its_backoff_restarted(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")
    await _answer(fake_redis, store, "a1")
    await _claim_continuation(fake_redis, store, "a1")
    await _claim_continuation(fake_redis, store, "a1", days=2)
    next_attempt_ms = int(datetime.now(UTC).timestamp() * 1000) + 1000

    assert await store.open_continuation_giveup(fake_redis, "a1", next_attempt_ms)

    record = await fake_redis.hgetall(store.continuation_due_key("a1"))
    assert record["attempts"] == "0"
    assert int(record["giveup_since"]) <= int(datetime.now(UTC).timestamp() * 1000)
    assert await fake_redis.zscore(store.continuation_due_index_key, "a1") == next_attempt_ms
    # Opened once: a second open writes nothing.
    assert not await store.open_continuation_giveup(fake_redis, "a1", next_attempt_ms + 5000)
    assert await fake_redis.hgetall(store.continuation_due_key("a1")) == record
    assert await fake_redis.zscore(store.continuation_due_index_key, "a1") == next_attempt_ms
    # A record gone opens nothing.
    await store.clear_continuation_due(fake_redis, "a1")
    assert not await store.open_continuation_giveup(fake_redis, "a1", next_attempt_ms)
    assert await fake_redis.hgetall(store.continuation_due_key("a1")) == {}


async def test_a_live_drive_moves_a_continuation_dues_deadline_and_ends_its_giveup(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")
    await _answer(fake_redis, store, "a1")
    await store.open_continuation_giveup(fake_redis, "a1", int(datetime.now(UTC).timestamp() * 1000))
    due = await _claim_continuation(fake_redis, store, "a1")
    fake_redis.time += _HORIZON

    before_ms = int(datetime.now(UTC).timestamp() * 1000)
    assert await store.mark_drive_alive(fake_redis, due, _HORIZON)

    moved = await _claim_continuation(fake_redis, store, "a1", days=2)
    assert moved.deadline_ms >= before_ms + _HORIZON * 1000
    assert moved.giveup_since is None
    assert await fake_redis.ttl(store.continuation_due_key("a1")) == CONTINUATION_DUE_TTL_HORIZONS * _HORIZON
    assert await fake_redis.ttl(store.run_parks_key(_RID)) >= CONTINUATION_DUE_TTL_HORIZONS * _HORIZON


async def test_a_live_drive_moves_a_resumes_deadline_by_its_ids(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")
    await _answer(fake_redis, store, "a1")
    await store.open_continuation_giveup(fake_redis, "a1", int(datetime.now(UTC).timestamp() * 1000))
    score = await fake_redis.zscore(store.continuation_due_index_key, "a1")
    fake_redis.time += _HORIZON

    before_ms = int(datetime.now(UTC).timestamp() * 1000)
    assert await store.mark_resume_drive_alive(fake_redis, "a1", _RID, _HORIZON)

    record = await fake_redis.hgetall(store.continuation_due_key("a1"))
    assert int(record["deadline_ms"]) >= before_ms + _HORIZON * 1000
    assert "giveup_since" not in record
    assert await fake_redis.zscore(store.continuation_due_index_key, "a1") == score
    assert await fake_redis.ttl(store.continuation_due_key("a1")) == CONTINUATION_DUE_TTL_HORIZONS * _HORIZON
    assert await fake_redis.ttl(store.run_parks_key(_RID)) >= CONTINUATION_DUE_TTL_HORIZONS * _HORIZON


async def test_a_live_drive_moves_the_deadline_of_a_resume_with_no_run(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1", run_delivery_id=None)
    await _answer(fake_redis, store, "a1")

    before_ms = int(datetime.now(UTC).timestamp() * 1000)
    assert await store.mark_resume_drive_alive(fake_redis, "a1", None, 2 * _HORIZON)

    moved = await _claim_continuation(fake_redis, store, "a1")
    assert moved.deadline_ms >= before_ms + 2 * _HORIZON * 1000


async def test_a_live_drive_moves_a_kill_dues_deadline_and_extends_the_runs_mark(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")
    assert await _enqueue_kill(fake_redis, store, "a1", horizon=_HORIZON) == "pruned"
    due = await _claim_kill(fake_redis, store, "a1")
    fake_redis.time += _HORIZON

    before_ms = int(datetime.now(UTC).timestamp() * 1000)
    assert await store.mark_drive_alive(fake_redis, due, _HORIZON)

    moved = await _claim_kill(fake_redis, store, "a1", days=2)
    assert moved.deadline_ms >= before_ms + _HORIZON * 1000
    record_ttl = await fake_redis.ttl(store.kill_due_key("a1"))
    assert record_ttl == KILL_DUE_TTL_HORIZONS * _HORIZON
    assert await fake_redis.ttl(store.run_killed_key(_RID)) >= record_ttl
    assert await fake_redis.ttl(store.run_parks_key(_RID)) >= record_ttl


async def test_a_deadline_move_of_a_record_gone_writes_nothing(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")
    await _answer(fake_redis, store, "a1")
    due = await _claim_continuation(fake_redis, store, "a1")
    await store.clear_continuation_due(fake_redis, "a1")

    assert not await store.mark_drive_alive(fake_redis, due, _HORIZON)
    assert not await store.mark_resume_drive_alive(fake_redis, "a1", _RID, _HORIZON)

    assert await fake_redis.hgetall(store.continuation_due_key("a1")) == {}


async def test_the_open_members_of_a_run_are_those_the_machinery_still_holds(fake_redis):
    store = InteractionStore("t:")
    for iid in ("pending", "resuming", "killed", "lapsed"):
        await _add(fake_redis, store, iid)
    await _answer(fake_redis, store, "resuming")
    await fake_redis.delete(store.state_key("lapsed"))
    assert await _enqueue_kill(fake_redis, store, "killed") == "pruned"

    assert await store.run_members(fake_redis, _RID) == ["killed", "lapsed", "pending", "resuming"]
    assert await store.open_run_members(fake_redis, _RID) == ["killed", "pending", "resuming"]
    assert await store.open_run_members(fake_redis, "rd-none") == []


async def test_a_park_is_open_while_its_question_its_resume_its_giveup_or_its_kill_is_owed_and_closed_at_each_close(
    fake_redis,
):
    store = InteractionStore("t:")
    for iid in ("asked", "answered", "killed"):
        await _add(fake_redis, store, iid)
    await _answer(fake_redis, store, "answered")
    await _claim_continuation(fake_redis, store, "answered")
    assert await store.open_continuation_giveup(fake_redis, "answered", int(datetime.now(UTC).timestamp() * 1000))
    assert await _enqueue_kill(fake_redis, store, "killed") == "pruned"
    assert await store.open_run_members(fake_redis, _RID) == ["answered", "asked", "killed"]

    assert await store.prune_pending(fake_redis, "asked", "gr", reason="cancelled") == "pruned"
    assert await store.open_run_members(fake_redis, _RID) == ["answered", "killed"]
    await store.clear_continuation_due(fake_redis, "answered")
    assert await store.open_run_members(fake_redis, _RID) == ["killed"]
    await store.clear_kill_due(fake_redis, "killed")
    assert await store.open_run_members(fake_redis, _RID) == []


async def test_an_unconfigured_interactions_store_holds_no_open_park_of_a_run(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(parked_runs, "interactions_store_configured", lambda: False)

    assert await parked_runs.open_run_parks(_RID) == []


async def test_a_park_of_a_dead_run_is_refused_and_nothing_is_written(fake_redis):
    from tai42_contract.interactions import ParkRunTakenDownError

    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")
    await _enqueue_kill(fake_redis, store, "a1")

    with pytest.raises(ParkRunTakenDownError, match="p2"):
        await _add(fake_redis, store, "p2")

    assert await store.get_state(fake_redis, "p2") is None
    assert await store.run_members(fake_redis, _RID) == ["a1"]
    assert await fake_redis.zrangebyscore(store.open_key, 0, 2**63) == []


async def test_the_kill_target_and_its_record_carry_the_continuation_tool(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")

    target = await store.read_kill_target(fake_redis, "a1")
    assert target is not None
    assert target.continuation_tool == "resume_tool"

    await _enqueue_kill(fake_redis, store, "a1")
    due = await store.claim_kill_retry(fake_redis, "a1", datetime.now(UTC) + timedelta(hours=1), 1000, 60_000)
    assert isinstance(due, KillDue)
    assert due.continuation_tool == "resume_tool"


async def test_the_kill_target_of_a_running_entry_reads_the_tool_off_its_due_record(fake_redis):
    store = InteractionStore("t:")
    await _add(fake_redis, store, "a1")
    now = datetime.now(UTC)
    await store.record_answer(
        fake_redis,
        InteractionResponse(interaction_id="a1", answer="y", answered_by="op", answered_at=now),
        "gr",
        60,
        continuation_horizon=3600,
        continuation_first_attempt_at_ms=int(now.timestamp() * 1000) + 10_000,
    )
    await fake_redis.delete(store.state_key("a1"))

    target = await store.read_kill_target(fake_redis, "a1")
    assert target is not None
    assert target.kind == "running"
    assert target.continuation_tool == "resume_tool"
