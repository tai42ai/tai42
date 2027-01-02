"""The turn-engine cost bounds: the per-address token bucket with its paid
slow-down / silent-drop cooldown, the per-thread FIFO overflow, and the global
concurrency semaphore."""

from __future__ import annotations

import asyncio
import logging

import pytest
from tai42_contract.conversations import ThreadQueueOverflowError
from tai42_kit.client_epoch import advance_client_epoch, current_client_epoch
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.settings import reset_all_settings, sweep_stale_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time, poll_until, wait_reached

from tai42_skeleton.app.retired_generations import certify_retired_generation
from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations.caps import AddressAdmission, ThreadBusyError, TurnCaps
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.utils import redis_lease as redis_lease_module

from .conftest import (
    _api_route,
    fixed_settings,
    hold_thread_turn,
)
from .fake_record_redis import FakeRecordRedis


@pytest.fixture
def small_settings(monkeypatch) -> ConversationsSettings:
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "2")
    monkeypatch.setenv("CONVERSATIONS_THREAD_QUEUE_DEPTH", "2")
    monkeypatch.setenv("CONVERSATIONS_MAX_CONCURRENT_TURNS", "1")
    return ConversationsSettings()


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


def test_token_bucket_admits_then_sheds_with_reply_then_silent(monkeypatch, small_settings):
    clock = _Clock()
    monkeypatch.setattr(caps_module.time, "monotonic", clock.monotonic)
    caps = TurnCaps(lambda: small_settings)

    # Capacity is one hour's worth of turns (2 here): the first two are admitted.
    assert caps.admit_address("+1") is AddressAdmission.ADMIT
    assert caps.admit_address("+1") is AddressAdmission.ADMIT
    # The next over-limit hit is paid ONE slow-down reply; later hits in the window drop.
    assert caps.admit_address("+1") is AddressAdmission.SHED_WITH_REPLY
    assert caps.admit_address("+1") is AddressAdmission.SHED_SILENT
    assert caps.admit_address("+1") is AddressAdmission.SHED_SILENT

    # A different address has its own independent bucket.
    assert caps.admit_address("+2") is AddressAdmission.ADMIT

    # After the cooldown window (one token's refill interval) a fresh slow-down reply is
    # paid again — one paid reply per window.
    clock.now += 3600.0 / small_settings.per_address_turns_per_hour + 0.01
    # That interval also refilled ~one token, so the address is admitted again first.
    assert caps.admit_address("+1") is AddressAdmission.ADMIT
    assert caps.admit_address("+1") is AddressAdmission.SHED_WITH_REPLY


def test_a_spent_bucket_survives_and_a_quiet_one_is_dropped(monkeypatch, small_settings):
    # The bucket map is keyed by a sender-chosen value, so it is evicted: a still-sending
    # address keeps its SPENT bucket (dropping it hands back unearned tokens); one quiet
    # for a full refill window is dropped.
    clock = _Clock()
    monkeypatch.setattr(caps_module.time, "monotonic", clock.monotonic)
    caps = TurnCaps(lambda: small_settings)
    assert caps.admit_address("+1") is AddressAdmission.ADMIT
    assert caps.admit_address("+1") is AddressAdmission.ADMIT
    assert caps.admit_address("+1") is AddressAdmission.SHED_WITH_REPLY
    assert len(caps._buckets) == 1

    # Inside the window (one token takes 1800s to refill at 2/hour), the spent bucket is
    # still there and still shedding.
    clock.now += 1000.0
    assert caps.admit_address("+1") is AddressAdmission.SHED_SILENT
    assert len(caps._buckets) == 1

    # Quiet for a full refill window: the entry is gone, and the address that DID keep
    # sending is unaffected by that eviction.
    clock.now += caps_module._BUCKET_IDLE_SECONDS + 1
    assert len(caps._buckets) == 0
    assert caps.admit_address("+1") is AddressAdmission.ADMIT


def test_the_bucket_map_is_bounded_under_address_churn(monkeypatch):
    # A flood of never-seen addresses cannot grow the map past its bound: each bucket is
    # live for a refill hour, so without the bound one worker holds one bucket per address
    # sent in that hour.
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "2")
    monkeypatch.setenv("CONVERSATIONS_ADDRESS_BUCKET_MAX_ENTRIES", "16")
    caps = TurnCaps(fixed_settings(ConversationsSettings()))
    for index in range(500):
        assert caps.admit_address(f"+{index}") is AddressAdmission.ADMIT
    assert len(caps._buckets) == 16


def test_thread_queue_overflow_is_loud(small_settings):
    caps = TurnCaps(lambda: small_settings)
    caps.reserve_thread_slot("t")  # 1
    caps.reserve_thread_slot("t")  # 2 (depth == 2)
    with pytest.raises(ThreadQueueOverflowError):
        caps.reserve_thread_slot("t")
    # A different thread is independent.
    caps.reserve_thread_slot("other")


def test_release_thread_slot_is_the_abort_mirror(small_settings):
    # An aborted accept must give its reservation back: no ``run_reserved`` will consume
    # it, so the FIFO would otherwise leak a slot per abort.
    caps = TurnCaps(lambda: small_settings)
    caps.reserve_thread_slot("t")
    caps.reserve_thread_slot("t")  # depth == 2, the thread is full
    caps.release_thread_slot("t")
    caps.reserve_thread_slot("t")  # the abandoned reservation came back
    with pytest.raises(ThreadQueueOverflowError):
        caps.reserve_thread_slot("t")


async def test_run_reserved_releases_the_slot(small_settings):
    caps = TurnCaps(lambda: small_settings)
    caps.reserve_thread_slot("t")
    async with caps.run_reserved("t"):
        pass
    # The slot is released, so the thread can be reserved to its full depth again.
    caps.reserve_thread_slot("t")
    caps.reserve_thread_slot("t")


@in_virtual_time
async def test_global_semaphore_bounds_concurrency(small_settings):
    caps = TurnCaps(lambda: small_settings)  # max_concurrent_turns == 1
    entered = asyncio.Event()
    release = asyncio.Event()
    second_entered = asyncio.Event()

    async def first():
        caps.reserve_thread_slot("a")
        async with caps.run_reserved("a"):
            entered.set()
            await release.wait()

    async def second():
        await entered.wait()
        caps.reserve_thread_slot("b")
        async with caps.run_reserved("b"):
            second_entered.set()

    t1 = asyncio.create_task(first())
    t2 = asyncio.create_task(second())
    await entered.wait()
    # The single global slot is held by ``first``; ``second`` cannot enter yet.
    await asyncio.sleep(0.02)
    assert not second_entered.is_set()
    release.set()
    await asyncio.gather(t1, t2)
    assert second_entered.is_set()


@in_virtual_time
async def test_a_turn_gives_its_slot_back_once_and_keeps_its_thread_s_order(small_settings):
    caps = TurnCaps(lambda: small_settings)  # max_concurrent_turns == 1
    given_back = asyncio.Event()
    release = asyncio.Event()
    entered: list[str] = []

    async def first():
        caps.reserve_thread_slot("a")
        async with caps.run_reserved("a") as slot:
            entered.append("a")
            slot.give_back()
            slot.give_back()
            given_back.set()
            await release.wait()

    async def other(thread: str):
        await given_back.wait()
        caps.reserve_thread_slot(thread)
        async with caps.run_reserved(thread):
            entered.append(thread)
            await release.wait()

    tasks = [asyncio.create_task(first()), asyncio.create_task(other("b")), asyncio.create_task(other("c"))]
    tasks.append(asyncio.create_task(other("a")))
    await given_back.wait()
    await asyncio.sleep(0.05)
    # The slot went back once: one other thread runs, the third waits on the ceiling, the same thread on its order.
    assert entered == ["a", "b"]
    release.set()
    await asyncio.gather(*tasks)
    assert sorted(entered) == ["a", "a", "b", "c"]


@in_virtual_time
async def test_same_thread_runs_serialize_in_arrival_order(monkeypatch):
    # Two turns for the SAME thread never overlap; the global ceiling is raised so the
    # serialization under test is the per-thread lock, not the semaphore.
    monkeypatch.setenv("CONVERSATIONS_MAX_CONCURRENT_TURNS", "8")
    caps = TurnCaps(fixed_settings(ConversationsSettings()))
    order: list[str] = []
    first_in = asyncio.Event()
    let_first_finish = asyncio.Event()

    async def first():
        caps.reserve_thread_slot("t")
        async with caps.run_reserved("t"):
            order.append("first-enter")
            first_in.set()
            await let_first_finish.wait()
            order.append("first-exit")

    async def second():
        await first_in.wait()
        caps.reserve_thread_slot("t")
        async with caps.run_reserved("t"):
            order.append("second-enter")

    t1 = asyncio.create_task(first())
    t2 = asyncio.create_task(second())
    await first_in.wait()
    await asyncio.sleep(0.02)
    # ``second`` is queued behind the per-thread lock and has not entered.
    assert order == ["first-enter"]
    let_first_finish.set()
    await asyncio.gather(t1, t2)
    assert order == ["first-enter", "first-exit", "second-enter"]


async def test_distinct_threads_run_concurrently(monkeypatch):
    # Serialization is PER THREAD only: two different threads run at once under a global
    # ceiling that admits both, so one slow thread never blocks another conversation.
    monkeypatch.setenv("CONVERSATIONS_MAX_CONCURRENT_TURNS", "8")
    caps = TurnCaps(fixed_settings(ConversationsSettings()))
    both_in = asyncio.Event()
    count = 0

    async def run(thread: str):
        nonlocal count
        caps.reserve_thread_slot(thread)
        async with caps.run_reserved(thread):
            count += 1
            if count == 2:
                both_in.set()
            await wait_reached(both_in, "both runs inside")

    await asyncio.wait_for(asyncio.gather(run("a"), run("b")), timeout=WAIT_TIMEOUT_S)
    assert count == 2


@pytest.fixture
def fresh_caps_singleton():
    """A caps singleton built inside the test and dropped after it, so the process-wide
    instance a reload now KEEPS never leaks between tests."""
    caps_module._CAPS_CACHE.clear()
    try:
        yield
    finally:
        caps_module._CAPS_CACHE.clear()


@in_virtual_time
async def test_a_settings_reload_keeps_a_live_thread_serialized(monkeypatch, fresh_caps_singleton):
    # The reload hook must not hand the next message a fresh FIFO: two turns for one
    # thread would then run at once against a single agent checkpoint.
    monkeypatch.setenv("CONVERSATIONS_MAX_CONCURRENT_TURNS", "4")
    caps = caps_module.get_turn_caps()
    inside: list[str] = []
    first_in = asyncio.Event()
    let_first_finish = asyncio.Event()

    async def first():
        caps.reserve_thread_slot("t")
        async with caps.run_reserved("t"):
            inside.append("A")
            first_in.set()
            await let_first_finish.wait()
            inside.remove("A")

    async def second():
        reloaded = caps_module.get_turn_caps()
        reloaded.reserve_thread_slot("t")
        async with reloaded.run_reserved("t"):
            inside.append("B")

    t1 = asyncio.create_task(first())
    await first_in.wait()
    monkeypatch.setenv("CONVERSATIONS_MAX_CONCURRENT_TURNS", "8")
    reset_all_settings()

    t2 = asyncio.create_task(second())
    await asyncio.sleep(0.02)
    assert inside == ["A"]
    # Same instance, new bounds: the reload took effect without dropping live state.
    assert caps_module.get_turn_caps() is caps
    assert caps.settings.max_concurrent_turns == 8

    let_first_finish.set()
    await asyncio.gather(t1, t2)
    assert inside == ["B"]


def test_a_retired_settings_generation_is_not_held_by_the_caps(fresh_caps_singleton, caplog):
    # The caps singleton outlives every reload; it must not keep the retired generation's
    # settings instance alive, or every retire sweep reports a stale-config leak.
    reset_all_settings()
    caps = caps_module.get_turn_caps()
    retired = current_client_epoch()
    advance_client_epoch()

    with caplog.at_level(logging.ERROR, logger="tai42_kit.settings.cache_registry"):
        reset_all_settings()
        certify_retired_generation(retired)

    held = [h for h in sweep_stale_settings(retired) if h.settings_type.endswith(".ConversationsSettings")]
    assert held == []
    assert "ConversationsSettings" not in caplog.text
    # The same live instance keeps serving under the new generation.
    assert caps_module.get_turn_caps() is caps


@in_virtual_time
async def test_a_reload_that_lowers_the_ceiling_counts_the_turns_already_running(monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_MAX_CONCURRENT_TURNS", "2")
    current = ConversationsSettings()
    caps = TurnCaps(lambda: current)
    running = 0
    peak = 0
    let_finish = asyncio.Event()

    async def run(thread: str):
        nonlocal running, peak
        caps.reserve_thread_slot(thread)
        async with caps.run_reserved(thread):
            running += 1
            peak = max(peak, running)
            await let_finish.wait()
            running -= 1

    first = [asyncio.create_task(run(t)) for t in ("a", "b")]
    await poll_until(lambda: running == 2)

    monkeypatch.setenv("CONVERSATIONS_MAX_CONCURRENT_TURNS", "1")
    current = ConversationsSettings()
    caps.reconfigure()
    third = asyncio.create_task(run("c"))
    await asyncio.sleep(0.02)
    # The two already running count against the lowered ceiling, so the third waits.
    assert running == 2

    let_finish.set()
    await asyncio.gather(*first, third)
    assert peak == 2


# -- the sync-door acquisition bound ------------------------------------------------------
#
# A live-caller sync door bounds the WHOLE acquisition (local FIFO lock + cross-worker lease +
# global gate); a background turn passes no bound and waits unbounded.


@in_virtual_time
async def test_sync_door_bound_refuses_a_held_local_lock_promptly():
    # In-memory (the lease is a no-op), so the ONLY thing holding a second caller is this
    # worker's FIFO lock. Red half: an UNBOUNDED waiter hangs behind the held lock. Green half:
    # a bounded waiter refuses PROMPTLY with ThreadBusyError, its FIFO reservation given back.
    caps = TurnCaps(fixed_settings(ConversationsSettings()))
    held = asyncio.Event()
    release = asyncio.Event()

    holder_task = asyncio.create_task(hold_thread_turn(caps, "T", held, release))
    await held.wait()

    # Red half: with no bound the second caller never resolves while the lock is held.
    async def unbounded_waiter() -> None:
        caps.reserve_thread_slot("T")
        async with caps.run_reserved("T"):
            pass

    waiter_task = asyncio.create_task(unbounded_waiter())
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(waiter_task), timeout=0.1)

    # Green half: the bound turns that same wait into a prompt, loud refusal.
    before = caps._thread_waiters.get("T", 0)
    caps.reserve_thread_slot("T")
    with pytest.raises(ThreadBusyError, match="busy with an in-flight turn"):
        async with caps.run_reserved("T", acquire_timeout_seconds=0.05):
            pass
    # The loser's FIFO reservation was released exactly once — back to the pre-attempt count.
    assert caps._thread_waiters.get("T", 0) == before

    # The holder was undisturbed; once it releases, a bounded caller succeeds.
    waiter_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter_task
    release.set()
    await holder_task
    caps.reserve_thread_slot("T")
    async with caps.run_reserved("T", acquire_timeout_seconds=0.05):
        pass


@pytest.fixture
def fake_lease(monkeypatch) -> tuple[FakeRecordRedis, ConversationsSettings]:
    """A shared fake redis wired as the conversations store, so a lease key can be pre-set
    under a FOREIGN token to stand in for a sibling worker holding the thread."""
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    fake = FakeRecordRedis()
    monkeypatch.setattr(redis_lease_module, "client_ctx", client_ctx_yielding(fake))
    return fake, ConversationsSettings()


@in_virtual_time
async def test_sync_door_bound_refuses_a_foreign_cross_worker_lease(fake_lease):
    # A sibling worker holds the thread's Redis lease under its own token. A bounded acquisition
    # refuses with ThreadBusyError WITHIN the bound, and the foreign lease key is left untouched.
    fake, settings = fake_lease
    key = settings.keyspace.thread_lease_key("T")
    await fake.set(key, "foreign-token", px=120_000, nx=True)

    caps = TurnCaps(lambda: settings)
    caps.reserve_thread_slot("T")
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(ThreadBusyError, match="busy with an in-flight turn"):
        async with caps.run_reserved("T", acquire_timeout_seconds=0.1):
            pass
    assert loop.time() - started == pytest.approx(0.1)
    # The foreign lease is untouched (its token never matched), and the reservation is released.
    assert fake._strings.get(key) == "foreign-token"
    assert caps._thread_waiters.get("T", 0) == 0


@in_virtual_time
async def test_sync_door_bound_never_arms_the_turn_body():
    # The bound covers ACQUISITION only: on a free thread a tiny bound must not fire even when
    # the body runs far longer than it — a HITL pause inside the turn is never cut short.
    caps = TurnCaps(fixed_settings(ConversationsSettings()))
    caps.reserve_thread_slot("T")
    async with caps.run_reserved("T", acquire_timeout_seconds=0.05):
        await asyncio.sleep(0.2)


@in_virtual_time
async def test_background_turn_waits_unbounded_behind_a_held_lock():
    # The background turn caller passes no bound: it waits behind an in-flight turn and completes
    # when the holder releases — never a ThreadBusyError.
    caps = TurnCaps(fixed_settings(ConversationsSettings()))
    held = asyncio.Event()
    release = asyncio.Event()
    done = asyncio.Event()

    async def waiter() -> None:
        caps.reserve_thread_slot("T")
        async with caps.run_reserved("T"):
            done.set()

    holder_task = asyncio.create_task(hold_thread_turn(caps, "T", held, release))
    await held.wait()
    waiter_task = asyncio.create_task(waiter())
    await asyncio.sleep(0.1)
    assert not done.is_set()  # still waiting, unbounded, no raise
    release.set()
    await asyncio.gather(holder_task, waiter_task)
    assert done.is_set()


def test_reconfigure_re_rates_a_live_bucket(monkeypatch):
    # Lowering the per-hour rate and reloading must bind the address that keeps sending —
    # the very one the reduction was made for — not just addresses first seen after it.
    clock = _Clock()
    monkeypatch.setattr(caps_module.time, "monotonic", clock.monotonic)
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1000")
    current = ConversationsSettings()
    caps = TurnCaps(lambda: current)
    for _ in range(40):
        assert caps.admit_address("abuser") is AddressAdmission.ADMIT

    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "5")
    current = ConversationsSettings()
    caps.reconfigure()

    bucket = caps._buckets["abuser"]
    assert bucket.capacity == 5.0
    assert bucket.refill_per_second == 5 / 3600.0
    # Tokens (~960 under the old rate) are clamped DOWN to the new capacity; none handed back.
    assert bucket.tokens == 5.0
    for _ in range(5):
        assert caps.admit_address("abuser") is AddressAdmission.ADMIT
    assert caps.admit_address("abuser") is AddressAdmission.SHED_WITH_REPLY


def test_a_per_hour_override_runs_a_bucket_at_its_own_rate(monkeypatch, small_settings):
    # An overridden key runs at its own per-hour rate while a key with no override stays on
    # the global cap (2 here), so the two never share one budget.
    clock = _Clock()
    monkeypatch.setattr(caps_module.time, "monotonic", clock.monotonic)
    caps = TurnCaps(lambda: small_settings)

    # The overridden key gets 4 turns; its bucket is created at the override rate.
    for _ in range(4):
        assert caps.admit_address("vip", per_hour=4) is AddressAdmission.ADMIT
    assert caps.admit_address("vip", per_hour=4) is AddressAdmission.SHED_WITH_REPLY

    # A key with no override is still bound by the global cap of 2.
    assert caps.admit_address("plain") is AddressAdmission.ADMIT
    assert caps.admit_address("plain") is AddressAdmission.ADMIT
    assert caps.admit_address("plain") is AddressAdmission.SHED_WITH_REPLY


def test_none_per_hour_runs_at_the_global_rate(monkeypatch, small_settings):
    # An explicit ``per_hour=None`` is byte-identical to omitting it: the global cap applies.
    clock = _Clock()
    monkeypatch.setattr(caps_module.time, "monotonic", clock.monotonic)
    caps = TurnCaps(lambda: small_settings)

    assert caps.admit_address("+1", per_hour=None) is AddressAdmission.ADMIT
    assert caps.admit_address("+1", per_hour=None) is AddressAdmission.ADMIT
    assert caps.admit_address("+1", per_hour=None) is AddressAdmission.SHED_WITH_REPLY
    assert caps._buckets["+1"].capacity == float(small_settings.per_address_turns_per_hour)


def test_a_reload_does_not_clobber_an_override(monkeypatch):
    # A settings reload re-rates live buckets to the global value, but an overridden key is
    # restored to its override rate on its next message (lazy re-rate), so the reload never
    # silently drops it onto the global cap.
    clock = _Clock()
    monkeypatch.setattr(caps_module.time, "monotonic", clock.monotonic)
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "2")
    current = ConversationsSettings()
    caps = TurnCaps(lambda: current)
    assert caps.admit_address("vip", per_hour=10) is AddressAdmission.ADMIT

    # Reload the GLOBAL cap; reconfigure transiently re-rates every live bucket to it.
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "3")
    current = ConversationsSettings()
    caps.reconfigure()
    assert caps._buckets["vip"].capacity == 3.0

    # The overridden key's next message restores its own rate in place: capacity and refill
    # are the override again, not the reloaded global 3 (tokens stay clamped down — a reload
    # only ever clamps, never hands back).
    assert caps.admit_address("vip", per_hour=10) is AddressAdmission.ADMIT
    assert caps._buckets["vip"].capacity == 10.0
    assert caps._buckets["vip"].refill_per_second == 10 / 3600.0

    # After a full refill window the bucket runs at 10/hour, not the global 3: ten admits.
    clock.now += 3600.0
    for _ in range(10):
        assert caps.admit_address("vip", per_hour=10) is AddressAdmission.ADMIT
    assert caps.admit_address("vip", per_hour=10) is AddressAdmission.SHED_WITH_REPLY


def test_a_changed_override_re_rates_the_bucket_in_place(monkeypatch, small_settings):
    # A message arriving with a different override than the bucket currently carries adopts
    # the new rate in place, clamping tokens down (never handing any back), just as a reload.
    clock = _Clock()
    monkeypatch.setattr(caps_module.time, "monotonic", clock.monotonic)
    caps = TurnCaps(lambda: small_settings)

    assert caps.admit_address("vip", per_hour=100) is AddressAdmission.ADMIT
    assert caps._buckets["vip"].capacity == 100.0
    # Lower the override: tokens are clamped down to the new capacity, none handed back.
    assert caps.admit_address("vip", per_hour=3) is AddressAdmission.ADMIT
    bucket = caps._buckets["vip"]
    assert bucket.capacity == 3.0
    assert bucket.refill_per_second == 3 / 3600.0
    assert bucket.tokens <= 3.0


def test_a_re_rate_never_refunds_a_drained_bucket(monkeypatch, small_settings):
    # The never-refund invariant across a rate change: a bucket drained to zero at one rate
    # stays shed when the same key next arrives with a DIFFERENT (even HIGHER) override. A
    # re-rate only ever clamps tokens down, so a raised ceiling does not resurrect a spent
    # budget — the clamp a mutation that refunds on re-rate would break.
    clock = _Clock()
    monkeypatch.setattr(caps_module.time, "monotonic", clock.monotonic)
    caps = TurnCaps(lambda: small_settings)

    # Drain the key to zero at a rate of 2: two admits, then the third hit sheds (empty).
    assert caps.admit_address("vip", per_hour=2) is AddressAdmission.ADMIT
    assert caps.admit_address("vip", per_hour=2) is AddressAdmission.ADMIT
    assert caps.admit_address("vip", per_hour=2) is AddressAdmission.SHED_WITH_REPLY
    assert caps._buckets["vip"].tokens < 1

    # Re-rate to a HIGHER override on the very next message, same instant (no refill): the
    # ceiling rises but the drained balance is NOT handed back — still shed, tokens < 1.
    result = caps.admit_address("vip", per_hour=50)
    assert result is not AddressAdmission.ADMIT
    assert caps._buckets["vip"].tokens < 1


@pytest.mark.parametrize(("own", "longest"), [(None, 30), (10, 10), (300, 300)])
def test_clamp_sync_wait_bounds_by_the_route_s_own_max_else_the_installation_s(own: int | None, longest: int) -> None:
    caps = TurnCaps(lambda: ConversationsSettings(sync_wait_max_seconds=30))
    route = _api_route(sync_wait_max_seconds=own)
    assert caps.clamp_sync_wait(longest - 1, route) == longest - 1
    assert caps.clamp_sync_wait(longest, route) == longest
    assert caps.clamp_sync_wait(99999, route) == longest


def test_effective_rate_is_the_route_override_else_the_global_rate() -> None:
    caps = TurnCaps(lambda: ConversationsSettings(per_address_turns_per_hour=40))
    assert caps.effective_rate(None) == 40
    assert caps.effective_rate(7) == 7


# -- hold_thread ----------------------------------------------------------------------------------


async def test_hold_thread_takes_no_gate_slot(small_settings):
    caps = TurnCaps(lambda: small_settings)  # max_concurrent_turns == 1
    caps.reserve_thread_slot("a")
    async with caps.run_reserved("a"), caps.hold_thread("b", acquire_timeout_seconds=0.5):
        assert caps._thread_waiters["b"] == 1
    assert caps._thread_waiters.get("b", 0) == 0


async def test_hold_thread_holds_the_threads_fifo_lock(small_settings):
    caps = TurnCaps(lambda: small_settings)
    async with caps.hold_thread("t", acquire_timeout_seconds=0.5):
        caps.reserve_thread_slot("t")
        with pytest.raises(ThreadBusyError, match="busy with an in-flight turn"):
            async with caps.run_reserved("t", acquire_timeout_seconds=0.05):
                pass
    caps.reserve_thread_slot("t")
    async with caps.run_reserved("t", acquire_timeout_seconds=0.05):
        pass


async def test_hold_thread_holds_the_threads_cross_worker_lease(fake_lease):
    fake, settings = fake_lease
    key = settings.keyspace.thread_lease_key("T")
    caps = TurnCaps(lambda: settings)

    async with caps.hold_thread("T", acquire_timeout_seconds=0.5):
        assert fake._strings.get(key)

    assert key not in fake._strings


async def test_hold_thread_waits_out_a_foreign_lease_only_to_its_bound(fake_lease):
    fake, settings = fake_lease
    key = settings.keyspace.thread_lease_key("T")
    await fake.set(key, "foreign-token", px=120_000, nx=True)
    caps = TurnCaps(lambda: settings)

    with pytest.raises(ThreadBusyError, match="busy with an in-flight turn"):
        async with caps.hold_thread("T", acquire_timeout_seconds=0.1):
            pass

    assert fake._strings.get(key) == "foreign-token"
    assert caps._thread_waiters.get("T", 0) == 0


async def test_hold_thread_on_a_full_queue_is_loud(small_settings):
    caps = TurnCaps(lambda: small_settings)
    caps.reserve_thread_slot("t")
    caps.reserve_thread_slot("t")  # depth == 2, the thread is full

    with pytest.raises(ThreadQueueOverflowError):
        async with caps.hold_thread("t", acquire_timeout_seconds=0.5):
            pass

    assert caps._thread_waiters["t"] == 2


async def test_hold_thread_behind_a_held_lock_refuses_at_its_bound_and_gives_its_place_back(small_settings):
    caps = TurnCaps(lambda: small_settings)
    held = asyncio.Event()
    release = asyncio.Event()

    holder_task = asyncio.create_task(hold_thread_turn(caps, "t", held, release))
    await wait_reached(held, "the held turn")

    with pytest.raises(ThreadBusyError, match="busy with an in-flight turn"):
        async with caps.hold_thread("t", acquire_timeout_seconds=0.05):
            pass

    assert caps._thread_waiters["t"] == 1
    release.set()
    await holder_task
    assert caps._thread_waiters.get("t", 0) == 0


async def test_hold_thread_gives_its_place_back_when_its_body_raises(small_settings):
    caps = TurnCaps(lambda: small_settings)

    held: list[int] = []

    async def body_that_fails() -> None:
        async with caps.hold_thread("t", acquire_timeout_seconds=0.5):
            held.append(caps._thread_waiters["t"])
            raise ValueError("the body failed")

    with pytest.raises(ValueError, match="the body failed"):
        await body_that_fails()

    assert held == [1]
    assert caps._thread_waiters.get("t", 0) == 0
    assert "t" not in caps._thread_locks
