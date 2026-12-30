"""The park index library on an in-process Redis with Lua: every method, the lease, the codec."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel
from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind, error_kind
from tai42_contract.interactions import (
    ChainedResume,
    ResumeBuffered,
    ResumeHandedOff,
    RunEnd,
    RunFailed,
    SuspendedInteraction,
)

from tai42_kit.interactions import park_lease
from tai42_kit.interactions.park_index import (
    ENTRY_TTL_FLOOR_SECONDS,
    RESOLVED_FIELD,
    BarrierNotFoundError,
    DriveBegunError,
    DriveInProgressError,
    LeaseLostError,
    MemberAnsweredError,
    ParkIndex,
    ParkIndexCorruptError,
    ParkValueCodecError,
    ResolutionMissingError,
    ResolutionRecord,
    StepAlreadyResolvedError,
    Waiter,
    barrier_ttl_seconds,
    decode_value,
    encode_value,
    entry_ttl_seconds,
    step_id,
)
from tai42_kit.time_testing import in_virtual_time

from ._park_support import stored
from .conftest import REDELIVERY_HORIZON_SECONDS

THREAD = "thread-1"


async def _park(
    index: ParkIndex,
    members: list[str],
    *,
    thread: str = THREAD,
    fields: dict[str, str] | None = None,
    deadlines: dict[str, datetime | None] | None = None,
    barrier_ttl: int = 2000,
) -> str:
    step = step_id(members)
    await index.persist(
        thread_id=thread,
        step=step,
        entries={m: {"owner": "probe", "member": m} for m in members},
        expected=dict.fromkeys(members),
        deadlines=deadlines or dict.fromkeys(members),
        barrier_fields=fields,
        entry_ttl=dict.fromkeys(members, 1000),
        barrier_ttl=barrier_ttl,
    )
    return step


def test_a_namespace_must_be_lower_case_colon_segments(make_index: Any) -> None:
    for bad in ("", "Probe:park", "probe:", ":park", "probe park", "probe::park"):
        with pytest.raises(ValueError, match="namespace"):
            make_index(bad)
    assert make_index("probe:park-2").namespace == "probe:park-2"


def test_step_id_ignores_member_order() -> None:
    assert step_id(["b", "a"]) == step_id(["a", "b"])
    assert step_id(["a"]) != step_id(["a", "b"])


def test_ttls_floor_and_extend_past_the_deadline(horizon_app: None) -> None:
    assert entry_ttl_seconds(None) == ENTRY_TTL_FLOOR_SECONDS
    far = datetime.now(UTC) + timedelta(days=60)
    assert entry_ttl_seconds(far) > ENTRY_TTL_FLOOR_SECONDS
    assert barrier_ttl_seconds([None, far, datetime.now(UTC)]) == entry_ttl_seconds(far)
    assert barrier_ttl_seconds([]) == ENTRY_TTL_FLOOR_SECONDS


def test_a_far_deadline_entry_and_barrier_outlive_the_platform_park_by_the_redelivery_horizon() -> None:
    # The platform keeps a park resolvable for the redelivery horizon past its deadline, so a late
    # expiry reaper still resolves it; the entry and the barrier it reaches must still be there.
    horizon = 24 * 3600
    app = SimpleNamespace(interactions=SimpleNamespace(redelivery_horizon_seconds=lambda: horizon))
    with tai42_app.bound(app):
        far = datetime.now(UTC) + timedelta(days=40)
        remaining = math.ceil((far - datetime.now(UTC)).total_seconds())
        assert entry_ttl_seconds(far) >= remaining + horizon
        assert barrier_ttl_seconds([far, None]) >= remaining + horizon


async def test_persist_writes_entries_barrier_and_live_set_atomically(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a", "b"], fields={"note": "x"})

    entry = await index.read_entry("a")
    assert entry is not None
    assert entry["owner"] == "probe"
    assert index.tombstone_kind(entry) == "live"
    assert 990 <= await fake_redis.ttl(index.entry_key("a")) <= 1000
    barrier = await index.read_barrier(THREAD, step)
    assert barrier is not None
    assert barrier.expected == {"a": None, "b": None}
    assert barrier.outputs == {}
    assert barrier.fields == {"note": "x"}
    assert await fake_redis.smembers(index.live_set_key(THREAD)) == {step}
    assert 1990 <= await fake_redis.ttl(index.live_set_key(THREAD)) <= 2000
    assert await index.read_entry("never") is None
    assert await index.read_barrier(THREAD, "nope") is None


@pytest.mark.parametrize("name", ["expected", "deadlines", "output:a", ""])
async def test_a_park_refuses_a_field_the_index_owns_or_that_has_no_name(
    make_index: Any, fake_redis: Any, name: str
) -> None:
    index = make_index("probe:park")
    with pytest.raises(ValueError, match=r"owned by the park index|needs a name"):
        await _park(index, ["a"], fields={name: "{}"})
    assert await fake_redis.keys("*") == []


async def test_a_shorter_park_never_shortens_its_threads_live_set(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    await _park(index, ["a"])
    shorter = await _park(index, ["b"], barrier_ttl=1000)
    assert await fake_redis.ttl(index.barrier_key(THREAD, shorter)) <= 1000
    assert 1990 <= await fake_redis.ttl(index.live_set_key(THREAD)) <= 2000


async def test_a_longer_park_extends_its_threads_live_set(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    await _park(index, ["a"])
    await _park(index, ["b"], barrier_ttl=5000)
    assert 4990 <= await fake_redis.ttl(index.live_set_key(THREAD)) <= 5000


async def test_two_namespaces_on_one_redis_never_collide(make_index: Any) -> None:
    first, second = make_index("probe:park"), make_index("other:park")
    await _park(first, ["a"])
    assert await second.read_entry("a") is None
    assert await second.threads_with_live_barriers([THREAD]) == set()
    assert await first.threads_with_live_barriers([THREAD]) == {THREAD}


async def test_buffer_is_idempotent_and_reports_the_open_members(make_index: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a", "b", "c"])

    first = await index.buffer(THREAD, step, "b", {"answer": 1})
    assert (first.present, first.total, first.remaining) == (1, 3, ["a", "c"])
    again = await index.buffer(THREAD, step, "b", {"answer": 1})
    assert (again.present, again.remaining) == (1, ["a", "c"])
    barrier = await index.read_barrier(THREAD, step)
    assert barrier is not None
    assert barrier.outputs == {"b": {"answer": 1}}

    with pytest.raises(KeyError):
        await index.buffer(THREAD, step, "stranger", 1)
    with pytest.raises(BarrierNotFoundError):
        await index.buffer(THREAD, "gone", "a", 1)


async def test_a_different_answer_to_an_answered_member_is_refused_and_its_giver_never_waits(make_index: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a", "b"])
    await index.buffer(THREAD, step, "a", {"answer": 1})
    second = Waiter(ChainedResume("other_deliver", "tai42:chained-park:other", ()))

    with pytest.raises(MemberAnsweredError) as refused:
        await index.buffer(THREAD, step, "a", {"answer": 2}, waiter=second)

    assert (refused.value.thread_id, refused.value.step, refused.value.member) == (THREAD, step, "a")
    assert error_kind(refused.value) is ErrorKind.CONFLICT
    barrier = await index.read_barrier(THREAD, step)
    assert barrier is not None
    assert (barrier.outputs, barrier.waiters) == ({"a": {"answer": 1}}, ())
    assert await index.read_waited_step(second.chain_key) is None


async def test_a_buffered_contract_answer_keeps_its_type(make_index: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    await index.buffer(THREAD, step, "a", RunFailed(outcome={"why": "down"}))
    barrier = await index.read_barrier(THREAD, step)
    assert barrier is not None
    assert barrier.outputs == {"a": RunFailed(outcome={"why": "down"})}


def _after_the_command_naming(redis: Any, field: str, act: Callable[[], Awaitable[None]]) -> None:
    """Run ``act`` whole, once, between the first command that names ``field`` and the command after it."""
    execute, acted = redis.execute_command, False

    async def _execute(*args: Any, **options: Any) -> Any:
        nonlocal acted
        reply = await execute(*args, **options)
        if field in args and not acted:
            acted = True
            await act()
        return reply

    redis.execute_command = _execute


@pytest.mark.parametrize(
    ("other_lands_after", "last"),
    [("expected", "a"), ("output:a", "b")],
    ids=["before-its-write", "after-its-write"],
)
async def test_of_two_answers_given_at_the_same_moment_only_the_last_written_completes_the_step(
    make_index: Any, fake_redis: Any, other_lands_after: str, last: str
) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a", "b"])
    seen: dict[str, list[str]] = {}

    async def _other() -> None:
        seen["b"] = (await index.buffer(THREAD, step, "b", 2)).remaining

    _after_the_command_naming(fake_redis, other_lands_after, _other)
    seen["a"] = (await index.buffer(THREAD, step, "a", 1)).remaining

    first = "a" if last == "b" else "b"
    assert seen == {first: [last], last: []}
    barrier = await index.read_barrier(THREAD, step)
    assert barrier is not None
    assert barrier.outputs == {"a": 1, "b": 2}


async def test_a_buffer_racing_the_finalize_writes_nothing(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a", "b"])

    async def _finalized() -> None:
        await fake_redis.delete(index.barrier_key(THREAD, step))

    _after_the_command_naming(fake_redis, "expected", _finalized)
    with pytest.raises(StepAlreadyResolvedError):
        await index.buffer(THREAD, step, "a", 1)
    assert not await fake_redis.exists(index.barrier_key(THREAD, step))


async def test_set_barrier_fields_writes_a_live_barrier_and_never_resurrects(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    assert await index.set_barrier_fields(THREAD, step, {"state": "linked", "link": "[]"}) is True
    barrier = await index.read_barrier(THREAD, step)
    assert barrier is not None
    assert barrier.fields == {"state": "linked", "link": "[]"}

    await fake_redis.delete(index.barrier_key(THREAD, step))
    assert await index.set_barrier_fields(THREAD, step, {"state": "standalone"}) is False
    assert not await fake_redis.exists(index.barrier_key(THREAD, step))
    with pytest.raises(ValueError, match="owned"):
        await index.set_barrier_fields(THREAD, step, {"expected": "{}"})
    with pytest.raises(ValueError, match="owned"):
        await index.set_barrier_fields(THREAD, step, {"deadlines": "{}"})
    with pytest.raises(ValueError, match="owned"):
        await index.set_barrier_fields(THREAD, step, {"begun": "now"})


async def test_claim_is_won_once_and_released_on_exit(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    async with index.claim(THREAD, step) as lease:
        assert await lease.holds()
        with pytest.raises(DriveInProgressError):
            await index.claim(THREAD, step).acquire()
    assert not await fake_redis.exists(index.lease_key(THREAD, step))
    async with index.claim(THREAD, step) as again:
        assert await again.holds()


async def test_a_drive_begins_once_and_the_next_one_is_told_when(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    before = datetime.now(UTC)
    async with index.claim(THREAD, step) as lease:
        assert lease.begun is False
        await lease.begin()
        assert lease.begun is True
    began = await fake_redis.hget(index.barrier_key(THREAD, step), "begun")
    assert before <= datetime.fromisoformat(began) <= datetime.now(UTC)

    async with index.claim(THREAD, step) as again:
        with pytest.raises(DriveBegunError) as raised:
            await again.begin()
        assert again.begun is False
    assert (raised.value.thread_id, raised.value.step) == (THREAD, step)
    assert await fake_redis.hget(index.barrier_key(THREAD, step), "begun") == began
    barrier = await index.read_barrier(THREAD, step)
    assert barrier is not None
    assert "begun" not in barrier.fields


async def test_a_drive_that_lost_its_lease_or_its_step_begins_nothing(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    with pytest.raises(LeaseLostError):
        await index.claim(THREAD, step).begin()
    async with index.claim(THREAD, step) as lease:
        await fake_redis.set(index.lease_key(THREAD, step), "another-holder")
        with pytest.raises(LeaseLostError):
            await lease.begin()
        assert lease.begun is False
    assert not await fake_redis.hexists(index.barrier_key(THREAD, step), "begun")

    await fake_redis.delete(index.lease_key(THREAD, step))
    async with index.claim(THREAD, step) as lease:
        await fake_redis.delete(index.barrier_key(THREAD, step))
        with pytest.raises(BarrierNotFoundError):
            await lease.begin()
    assert not await fake_redis.exists(index.barrier_key(THREAD, step))


async def test_a_read_of_a_step_tells_when_its_drive_began_until_it_is_parked_again(
    make_index: Any, fake_redis: Any
) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])

    async def begun() -> datetime | None:
        barrier = await index.read_barrier(THREAD, step)
        assert barrier is not None
        return barrier.begun

    assert await begun() is None
    async with index.claim(THREAD, step) as lease:
        await lease.begin()
    assert await begun() == datetime.fromisoformat(await fake_redis.hget(index.barrier_key(THREAD, step), "begun"))
    await _park(index, ["a"])
    assert await begun() is None


async def test_a_step_whose_drive_began_is_finalized(make_index: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    async with index.claim(THREAD, step) as lease:
        await lease.begin()
        await index.finalize(lease, member_ids=["a"], resolution="terminal", value="done")
    assert await index.read_resolution(THREAD, step) == ResolutionRecord(THREAD, step, "terminal", "done")


async def test_closing_a_lease_never_swallows_a_cancel_of_the_closing_task(make_index: Any, fake_redis: Any) -> None:
    """A cancel requested of the task closing the lease propagates out of ``close``; the lease is still released."""
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    lease = await index.claim(THREAD, step).acquire()

    async def close_while_cancelled() -> str:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        await lease.close()
        return "close returned"

    closing = asyncio.ensure_future(close_while_cancelled())
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert not await fake_redis.exists(index.lease_key(THREAD, step))


@in_virtual_time
async def test_closing_a_lease_after_a_handled_cancel_returns_normally(make_index: Any, fake_redis: Any) -> None:
    """A close run while handling a cancel already delivered stops the heartbeat and releases without raising."""
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    lease = await index.claim(THREAD, step).acquire()

    async def handle_cancel_then_close() -> str:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await lease.close()
            return "closed inside the cancel handler"
        return "never cancelled"

    task = asyncio.ensure_future(handle_cancel_then_close())
    await asyncio.sleep(0)
    task.cancel()
    assert await task == "closed inside the cancel handler"
    assert not await fake_redis.exists(index.lease_key(THREAD, step))


async def test_finalize_tombstones_records_and_clears_under_the_lease(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a", "b"])
    async with index.claim(THREAD, step) as lease:
        await index.finalize(lease, member_ids=["a", "b"], resolution="terminal", value={"done": True})
        assert lease.consumed

    for member in ("a", "b"):
        entry = await index.read_entry(member)
        assert entry is not None
        assert index.tombstone_kind(entry) == "resolved"
        assert index.tombstone_coordinates(entry) == (THREAD, step)
        assert await fake_redis.ttl(index.entry_key(member)) == 2 * REDELIVERY_HORIZON_SECONDS
    assert await index.read_resolution(THREAD, step) == ResolutionRecord(THREAD, step, "terminal", {"done": True})
    assert await index.read_barrier(THREAD, step) is None
    assert not await fake_redis.exists(index.lease_key(THREAD, step))
    assert await fake_redis.smembers(index.live_set_key(THREAD)) == set()
    assert await index.run_resolutions(THREAD) == {step: ["a", "b"]}
    assert await index.threads_with_live_barriers([THREAD]) == set()


async def test_finalize_never_shortens_the_life_of_a_members_key(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["long", "short"])
    lives = {"long": 30 * REDELIVERY_HORIZON_SECONDS, "short": REDELIVERY_HORIZON_SECONDS}
    for member, seconds in lives.items():
        await fake_redis.expire(index.entry_key(member), seconds)
    async with index.claim(THREAD, step) as lease:
        await index.finalize(lease, member_ids=["long", "short"], resolution="terminal", value="done")

    assert await fake_redis.ttl(index.entry_key("long")) == lives["long"]
    assert await fake_redis.ttl(index.entry_key("short")) == 2 * REDELIVERY_HORIZON_SECONDS
    assert await fake_redis.ttl(index.resolution_key(THREAD, step)) == 2 * REDELIVERY_HORIZON_SECONDS


async def test_a_stale_token_cannot_finalize(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    stale = await index.claim(THREAD, step).acquire()
    await fake_redis.set(index.lease_key(THREAD, step), "another-holder")
    with pytest.raises(LeaseLostError):
        await index.finalize(stale, member_ids=["a"], resolution="terminal", value=1)
    entry = await index.read_entry("a")
    assert entry is not None
    assert index.tombstone_kind(entry) == "live"
    await stale.close()
    assert await fake_redis.get(index.lease_key(THREAD, step)) == "another-holder"


async def test_an_unacquired_or_consumed_lease_cannot_finalize(make_index: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    with pytest.raises(LeaseLostError):
        await index.finalize(index.claim(THREAD, step), member_ids=["a"], resolution="terminal", value=1)
    async with index.claim(THREAD, step) as lease:
        await index.finalize(lease, member_ids=["a"], resolution="terminal", value=1)
        with pytest.raises(LeaseLostError):
            await index.finalize(lease, member_ids=["a"], resolution="terminal", value=2)


async def test_finalize_refuses_an_unknown_resolution_and_an_unstorable_value(make_index: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    async with index.claim(THREAD, step) as lease:
        with pytest.raises(ParkIndexCorruptError):
            await index.finalize(lease, member_ids=["a"], resolution="maybe", value=1)  # type: ignore[arg-type]
        for unstorable in (object(), RunEnd(run_delivery_id="rd-1", result=object())):
            with pytest.raises(ParkValueCodecError):
                await index.finalize(lease, member_ids=["a"], resolution="terminal", value=unstorable)
        assert await lease.holds()


@in_virtual_time
async def test_a_finalize_under_a_handed_lease_consumes_it(
    make_index: Any, fake_redis: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(park_lease, "DRIVE_LEASE_HEARTBEAT_SECONDS", 0.01)
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    released: list[str] = []
    async with index.claim(THREAD, step) as lease:
        real_release = lease.release

        async def spy_release() -> None:
            released.append("released")
            await real_release()

        lease.release = spy_release  # type: ignore[method-assign]

        async def callee(handed: Any) -> None:
            await index.finalize(handed, member_ids=["a"], resolution="suspended", value={"parked": True})

        await callee(lease)
        await asyncio.sleep(0.05)
        assert lease.consumed
        assert not lease.lost
    assert released == []
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@in_virtual_time
async def test_the_heartbeat_renews_and_detects_a_stolen_lease(
    make_index: Any, fake_redis: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(park_lease, "DRIVE_LEASE_HEARTBEAT_SECONDS", 0.01)
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    key = index.lease_key(THREAD, step)
    async with index.claim(THREAD, step) as lease:
        await fake_redis.expire(key, 5)
        await asyncio.sleep(0.05)
        assert await fake_redis.ttl(key) > 5
        await fake_redis.set(key, "thief")
        await asyncio.sleep(0.05)
        assert lease.lost
        with pytest.raises(LeaseLostError):
            await index.finalize(lease, member_ids=["a"], resolution="terminal", value=1)
    assert any(r.levelno == logging.ERROR and "taken by another writer" in r.getMessage() for r in caplog.records)
    assert await fake_redis.get(key) == "thief"


@in_virtual_time
async def test_a_heartbeat_that_cannot_reach_redis_marks_the_lease_lost(
    make_index: Any, fake_redis: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(park_lease, "DRIVE_LEASE_HEARTBEAT_SECONDS", 0.01)
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    lease = await index.claim(THREAD, step).acquire()

    async def down(*_args: Any, **_kwargs: Any) -> Any:
        raise ConnectionError("redis down")

    monkeypatch.setattr(fake_redis, "eval", down)
    await asyncio.sleep(0.05)
    assert lease.lost
    assert any(r.levelno == logging.ERROR and "could not be renewed" in r.getMessage() for r in caplog.records)
    monkeypatch.undo()
    await lease.close()


async def test_a_resolved_tombstone_replays_its_record_and_a_missing_record_raises(
    make_index: Any, fake_redis: Any
) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    async with index.claim(THREAD, step) as lease:
        await index.finalize(lease, member_ids=["a"], resolution="aborted", value=RunFailed(outcome={"r": "kill"}))
    entry = await index.read_entry("a")
    assert entry is not None
    assert await index.read_tombstone_resolution(entry) == ResolutionRecord(
        THREAD, step, "aborted", RunFailed(outcome={"r": "kill"})
    )

    await fake_redis.delete(index.resolution_key(THREAD, step))
    with pytest.raises(ResolutionMissingError):
        await index.read_tombstone_resolution(entry)
    live = await _park(index, ["z"])
    live_entry = await index.read_entry("z")
    assert live_entry is not None
    assert live
    with pytest.raises(ParkIndexCorruptError):
        await index.read_tombstone_resolution(live_entry)


async def test_detach_writes_a_record_less_tombstone_and_never_overwrites(make_index: Any) -> None:
    index = make_index("probe:park")
    await _park(index, ["held"])
    await index.detach(["claimed", "held"])
    await index.detach([])

    detached = await index.read_entry("claimed")
    assert detached == {RESOLVED_FIELD: True}
    assert index.tombstone_kind(detached) == "detached"
    assert await index.read_tombstone_resolution(detached) is None
    held = await index.read_entry("held")
    assert held is not None
    assert index.tombstone_kind(held) == "live"


async def test_detach_sizes_the_tombstone_past_the_held_step_deadline(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    far = datetime.now(UTC) + timedelta(days=90)
    await index.detach(["floor"])
    await index.detach(["dated"], expiry_ats=[datetime.now(UTC) + timedelta(hours=1), far, None])

    # A detached tombstone lives at least the park-entry floor, never the short resolution TTL that
    # would let a held run's later, still-valid answer fire a key the tombstone no longer backs.
    floor_ttl = await fake_redis.ttl(index.entry_key("floor"))
    assert floor_ttl > 2 * REDELIVERY_HORIZON_SECONDS
    assert ENTRY_TTL_FLOOR_SECONDS - 5 <= floor_ttl <= ENTRY_TTL_FLOOR_SECONDS
    # Sized by the LATEST of the step's deadlines, past the floor.
    dated_ttl = await fake_redis.ttl(index.entry_key("dated"))
    assert dated_ttl > ENTRY_TTL_FLOOR_SECONDS
    assert abs(dated_ttl - entry_ttl_seconds(far)) <= 5


async def test_extend_horizon_grows_a_detached_tombstone_and_never_shrinks_it(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    await index.detach(["released"])
    base = await fake_redis.ttl(index.entry_key("released"))
    far = datetime.now(UTC) + timedelta(days=90)

    # A re-park notice on a released key grows the tombstone to outlast the run's new deadline, so
    # the held run's terminal still finds it.
    assert await index.extend_horizon("released", far) is True
    grown = await fake_redis.ttl(index.entry_key("released"))
    assert grown > base
    assert abs(grown - entry_ttl_seconds(far)) <= 5
    # A nearer deadline never shrinks it.
    assert await index.extend_horizon("released", datetime.now(UTC)) is True
    assert await fake_redis.ttl(index.entry_key("released")) == grown
    # The grown tombstone stays a detached tombstone (no barrier, no live set were written).
    entry = await index.read_entry("released")
    assert entry is not None
    assert index.tombstone_kind(entry) == "detached"


async def test_extend_horizon_returns_false_for_a_non_dict_entry(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    # A stored entry that is valid JSON but not a mapping backs no live entry or tombstone, so the
    # horizon cannot grow and the caller is told so rather than a shape error being papered over.
    await fake_redis.set(index.entry_key("weird"), json.dumps(["not", "a", "mapping"]))
    assert await index.extend_horizon("weird", datetime.now(UTC) + timedelta(hours=1)) is False


async def test_a_corrupt_record_or_entry_raises(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    value = json.dumps(encode_value(1))
    for malformed, said in (
        ({"resolution": "won", "value": value, "waiters": "[]"}, "unknown park resolution 'won'"),
        ({"resolution": "terminal", "waiters": "[]"}, "is malformed"),
        ({"resolution": "terminal", "value": value}, "lists no waiters"),
        ({"resolution": "terminal", "value": value, "waiters": json.dumps(['{"routing": {}}'])}, "malformed waiter"),
    ):
        await fake_redis.delete(index.resolution_key(THREAD, "s"))
        await fake_redis.hset(index.resolution_key(THREAD, "s"), mapping=malformed)
        with pytest.raises(ParkIndexCorruptError, match=said):
            await index.read_resolution(THREAD, "s")
    await fake_redis.set(index.entry_key("x"), "[1]")
    with pytest.raises(ParkIndexCorruptError):
        await index.read_entry("x")
    await fake_redis.hset(index.barrier_key(THREAD, "s"), mapping={"output:a": "1"})
    with pytest.raises(ParkIndexCorruptError):
        await index.read_barrier(THREAD, "s")


async def test_run_resolutions_and_their_drops(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    first = await _park(index, ["a"])
    async with index.claim(THREAD, first) as lease:
        await index.finalize(lease, member_ids=["a"], resolution="suspended", value=1)
    second = await _park(index, ["b", "c"])
    async with index.claim(THREAD, second) as lease:
        await index.finalize(lease, member_ids=["b", "c"], resolution="terminal", value=2)
    assert await index.run_resolutions(THREAD) == {first: ["a"], second: ["b", "c"]}

    assert await index.drop_resolution(THREAD, first, member_ids=["extra"]) == ["a", "extra"]
    assert await index.read_entry("a") is None
    assert await index.read_resolution(THREAD, first) is None
    assert await index.run_resolutions(THREAD) == {second: ["b", "c"]}

    await index.drop_run_resolutions(THREAD, keep=second)
    assert await index.read_resolution(THREAD, second) is not None
    assert await index.run_resolutions(THREAD) == {}
    await index.drop_run_resolutions(THREAD)
    assert await index.read_entry("b") is not None


async def test_a_kill_style_teardown_leaves_no_barrier_or_lease(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    earlier = await _park(index, ["old"])
    async with index.claim(THREAD, earlier) as lease:
        await index.finalize(lease, member_ids=["old"], resolution="suspended", value=1)
    step = await _park(index, ["a", "b"])

    async with index.claim(THREAD, step) as lease:
        await index.drop_run_resolutions(THREAD, keep=step)
        await index.finalize(lease, member_ids=["a", "b"], resolution="aborted", value=RunFailed(outcome={"k": 1}))

    assert await index.read_entry("old") is None
    assert await index.read_resolution(THREAD, earlier) is None
    for member in ("a", "b"):
        entry = await index.read_entry(member)
        assert entry is not None
        assert index.tombstone_kind(entry) == "resolved"
    assert not await fake_redis.exists(index.barrier_key(THREAD, step))
    assert not await fake_redis.exists(index.lease_key(THREAD, step))
    assert await index.run_resolutions(THREAD) == {step: ["a", "b"]}


async def test_threads_with_live_barriers(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    await _park(index, ["a"], thread="live")
    expired = await _park(index, ["b"], thread="expired")
    await fake_redis.delete(index.barrier_key("expired", expired))
    done = await _park(index, ["c"], thread="done")
    async with index.claim("done", done) as lease:
        await index.finalize(lease, member_ids=["c"], resolution="terminal", value=None)

    assert await index.threads_with_live_barriers(["live", "expired", "done", "never"]) == {"live"}
    assert await index.threads_with_live_barriers([]) == set()


async def test_extend_horizon_only_grows_a_live_park(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    far = datetime.now(UTC) + timedelta(days=90)

    assert await index.extend_horizon("a", far) is True
    assert await fake_redis.ttl(index.entry_key("a")) > ENTRY_TTL_FLOOR_SECONDS
    assert await fake_redis.ttl(index.barrier_key(THREAD, step)) > ENTRY_TTL_FLOOR_SECONDS
    assert await fake_redis.ttl(index.live_set_key(THREAD)) > ENTRY_TTL_FLOOR_SECONDS
    grown = await fake_redis.ttl(index.entry_key("a"))
    assert await index.extend_horizon("a", datetime.now(UTC)) is True
    assert await fake_redis.ttl(index.entry_key("a")) == grown

    assert await index.extend_horizon("never", far) is False
    async with index.claim(THREAD, step) as lease:
        await index.finalize(lease, member_ids=["a"], resolution="terminal", value=None)
    assert await index.extend_horizon("a", far) is False


async def test_extend_step_grows_the_steps_barrier_and_its_threads_live_set(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    sibling = await _park(index, ["b"])

    assert await index.extend_step(THREAD, step, 5000) is True

    for key in (index.barrier_key(THREAD, step), index.live_set_key(THREAD)):
        assert 4990 <= await fake_redis.ttl(key) <= 5000
    assert await fake_redis.ttl(index.barrier_key(THREAD, sibling)) <= 2000
    assert await fake_redis.ttl(index.entry_key("a")) <= 1000


@pytest.mark.parametrize("ttl_seconds", [1500, 0, -5])
async def test_extend_step_never_shrinks_a_life(make_index: Any, fake_redis: Any, ttl_seconds: int) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    before = await stored(fake_redis)
    assert await index.extend_step(THREAD, step, ttl_seconds) is True
    assert await stored(fake_redis) == before


async def test_extend_step_grows_a_barrier_that_lapses_before_its_threads_live_set(
    make_index: Any, fake_redis: Any
) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"], barrier_ttl=1000)
    await _park(index, ["b"], barrier_ttl=5000)
    assert await index.extend_step(THREAD, step, 3000) is True
    assert 2990 <= await fake_redis.ttl(index.barrier_key(THREAD, step)) <= 3000
    assert 4990 <= await fake_redis.ttl(index.live_set_key(THREAD)) <= 5000


async def test_extend_step_answers_false_for_a_gone_step_and_writes_nothing(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    await _park(index, ["b"])
    before = await stored(fake_redis)
    assert await index.extend_step(THREAD, "never", 5000) is False
    assert await stored(fake_redis) == before


async def test_extend_horizon_refuses_an_entry_without_coordinates(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    await fake_redis.set(index.entry_key("odd"), json.dumps({"owner": "someone"}))
    with pytest.raises(ParkIndexCorruptError):
        await index.extend_horizon("odd", None)


_SOON = datetime(2030, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)
_LATER = _SOON + timedelta(microseconds=1)


async def test_an_answer_reports_the_deadline_each_entry_stands_to(make_index: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a", "b", "c"], deadlines={"a": _LATER, "b": _SOON, "c": None})

    progress = await index.buffer(THREAD, step, "a", 1)

    assert progress.deadlines == {"a": _LATER, "b": _SOON, "c": None}
    assert progress.latest_deadline(progress.remaining) == _SOON
    assert progress.latest_deadline(["a", "b"]) == _LATER
    assert progress.latest_deadline(["c"]) is None
    assert progress.latest_deadline([]) is None
    barrier = await index.read_barrier(THREAD, step)
    assert barrier is not None
    assert (barrier.deadlines, barrier.fields) == (progress.deadlines, {})


async def test_a_barrier_without_deadlines_is_refused(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    await fake_redis.hdel(index.barrier_key(THREAD, step), "deadlines")

    with pytest.raises(ParkIndexCorruptError, match="no deadlines"):
        await index.read_barrier(THREAD, step)
    with pytest.raises(ParkIndexCorruptError, match="no deadlines"):
        await index.buffer(THREAD, step, "a", 1)


async def test_extending_an_entry_moves_its_deadline_alone_and_never_earlier(make_index: Any) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a", "b", "c"], deadlines={"a": _SOON, "b": _SOON, "c": None})

    for wanted in (_LATER, _SOON, None):
        assert await index.extend_horizon("b", wanted) is True
    assert await index.extend_horizon("c", _SOON) is True

    barrier = await index.read_barrier(THREAD, step)
    assert barrier is not None
    assert barrier.deadlines == {"a": _SOON, "b": _LATER, "c": _SOON}
    assert (await index.buffer(THREAD, step, "a", 1)).deadlines == barrier.deadlines


async def test_an_answer_reports_the_deadlines_though_the_step_ends_once_it_is_written(
    make_index: Any, fake_redis: Any
) -> None:
    index = make_index("probe:park")
    step = await _park(index, ["a", "b"], deadlines={"a": _SOON, "b": _LATER})

    async def _ended() -> None:
        await fake_redis.delete(index.barrier_key(THREAD, step))

    _after_the_command_naming(fake_redis, "output:a", _ended)
    progress = await index.buffer(THREAD, step, "a", 1)

    assert (progress.remaining, progress.latest_deadline(progress.remaining)) == (["b"], _LATER)


async def test_a_step_is_parked_with_the_deadline_of_every_entry(make_index: Any) -> None:
    index = make_index("probe:park")
    with pytest.raises(ValueError, match=r"no deadline given for \['b'\]"):
        await _park(index, ["a", "b"], deadlines={"a": None})
    assert await index.read_entry("a") is None


class _Foreign(BaseModel):
    x: int = 1


@pytest.mark.parametrize(
    "value",
    [
        SuspendedInteraction(interaction_id="i-1"),
        ResumeBuffered(remaining_ids=["i-2"]),
        ResumeBuffered(remaining_ids=["i-2"], resume_owner="probe_resume", expiry_at=_SOON),
        ResumeHandedOff(),
        RunFailed(outcome={"status": "error"}),
        RunEnd(run_delivery_id="rd-1", result={"plain": [1, "two", None]}),
        {"plain": [1, "two", None]},
        None,
        "text",
    ],
)
def test_the_codec_round_trips_every_tag(value: Any) -> None:
    decoded = decode_value(json.loads(json.dumps(encode_value(value))))
    assert decoded == value
    assert type(decoded) is type(value)


def test_the_codec_keeps_a_failed_terminals_reply() -> None:
    failed = RunFailed(outcome={"status": "error"}, reply="Sorry, that option is no longer available.")
    decoded = decode_value(json.loads(json.dumps(encode_value(failed))))
    assert isinstance(decoded, RunFailed)
    assert decoded == failed
    assert decoded.reply == "Sorry, that option is no longer available."


def test_the_codec_refuses_a_foreign_model_an_unserializable_value_and_an_unknown_tag() -> None:
    with pytest.raises(ParkValueCodecError, match="_Foreign"):
        encode_value(_Foreign())
    with pytest.raises(ParkValueCodecError):
        encode_value({"when": datetime.now(UTC)})
    for bad in ({"__contract__": "mystery", "data": 1}, {"data": 1}, "raw", {"__contract__": "value"}):
        with pytest.raises(ParkValueCodecError, match="unknown park value tag"):
            decode_value(bad)


def test_a_suspended_value_never_reads_as_a_plain_dict() -> None:
    encoded = encode_value(SuspendedInteraction(interaction_id="i-1"))
    assert encoded["__contract__"] == "suspended_interaction"
    assert isinstance(decode_value(encoded), SuspendedInteraction)


def test_importing_the_interactions_package_or_the_library_loads_no_redis() -> None:
    probe = (
        "import sys\n"
        "import tai42_kit.interactions\n"
        "import tai42_kit.interactions.park_index\n"
        "import tai42_kit.interactions.park_adoption\n"
        "print(sorted(m for m in sys.modules if m == 'redis' or m.startswith('redis.')))\n"
    )
    out = subprocess.run([sys.executable, "-c", probe], check=True, capture_output=True, text=True).stdout.strip()
    assert out == "[]"


async def test_the_index_refuses_misuse_loudly(make_index: Any) -> None:
    index, other = make_index("probe:park"), make_index("other:park")
    step = await _park(index, ["a"])
    with pytest.raises(ValueError, match="at least one field"):
        await index.set_barrier_fields(THREAD, step, {})
    async with other.claim(THREAD, step) as foreign:
        with pytest.raises(ValueError, match="claimed on this park index"):
            await index.finalize(foreign, member_ids=["a"], resolution="terminal", value=1)
    lease = index.claim(THREAD, step)
    assert await lease.holds() is False
    await lease.acquire()
    with pytest.raises(RuntimeError, match="acquired once"):
        await lease.acquire()
    await lease.close()
    await lease.close()
    assert not lease.consumed


async def test_a_consumed_lease_stops_its_heartbeat_before_a_renew(
    make_index: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A heartbeat waking after the finalize consumed its lease stops without renewing anything."""
    index = make_index("probe:park")
    step = await _park(index, ["a"])
    lease = await index.claim(THREAD, step).acquire()
    lease.consumed = True
    monkeypatch.setattr(park_lease, "DRIVE_LEASE_HEARTBEAT_SECONDS", 0.0)
    await lease._beat()
    assert not lease.lost
    await lease.close()


async def test_the_default_client_is_the_kits_pooled_redis_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no client factory, the index reaches Redis through the kit's pooled client for its settings."""
    import contextlib

    from tai42_kit import clients
    from tai42_kit.clients.settings import RedisConnectionSettings

    seen: list[Any] = []

    @contextlib.asynccontextmanager
    async def _client_ctx(client_cls: Any, settings: Any) -> AsyncIterator[Any]:
        seen.append((client_cls.__name__, settings.redis_url))
        yield "pooled-client"

    monkeypatch.setattr(clients, "client_ctx", _client_ctx)
    index = ParkIndex("probe:park", RedisConnectionSettings(redis_url="redis://probe"))
    async with index._client() as client:
        assert client == "pooled-client"
    assert seen == [("RedisClient", "redis://probe")]


async def test_live_steps_names_each_step_whose_barrier_stands(make_index: Any, fake_redis: Any) -> None:
    index = make_index("probe:park")
    assert await index.live_steps(THREAD) == []
    first = await _park(index, ["a"])
    second = await _park(index, ["b"])
    assert await index.live_steps(THREAD) == sorted([first, second])

    await fake_redis.delete(index.barrier_key(THREAD, second))
    assert await index.live_steps(THREAD) == [first]
    async with index.claim(THREAD, first) as lease:
        await index.finalize(lease, member_ids=["a"], resolution="terminal", value=1)
    assert await index.live_steps(THREAD) == []
