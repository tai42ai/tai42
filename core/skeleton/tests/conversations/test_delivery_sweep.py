"""The background recovery sweep: the periodic stalled-delivery pass, the lapsed-intake and
terminal-index passes the loop drives, and the sweep task's start/stop lifecycle.

The sweep decides WHETHER a record is picked up again — only once the dead worker's lease has
lapsed, never while another's is live."""

from __future__ import annotations

import asyncio
import time

import pytest
from tai42_kit.time_testing import poll_until

from tai42_skeleton.conversations import cache as cache_module
from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import delivery_sweep as delivery_sweep_module
from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.models import ConversationsIndexLayoutError, DeliveryStatus
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings

from .conftest import RETENTION, FakeManager, _channel_route, _FakeApp, create_record, sent
from .delivery_harness import (
    ScriptedSendChannel,
    answered_channel_record,
    delivery_claim,
    delivery_redis,
    delivery_settings_env,
    drain_spawned_deliveries,
    leftover_deliveries_cancelled,
    no_grace_timers,
    pass_delivery_lease,
    stored_record,
)
from .fake_record_redis import FakeRecordRedis

pytestmark = pytest.mark.usefixtures(
    delivery_redis.__name__,
    delivery_settings_env.__name__,
    no_grace_timers.__name__,
    leftover_deliveries_cancelled.__name__,
)

#: Every answer in this module is chunked at this width, so a handful of characters makes
#: a genuinely multi-chunk send.


@pytest.fixture
def store(delivery_redis: FakeRecordRedis) -> ConversationRecordStore:
    return ConversationRecordStore(ConversationsSettings())


def _wire_channel(monkeypatch, channel) -> None:
    manager = FakeManager(_channel_route())
    monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: manager)
    monkeypatch.setattr(delivery_module, "tai42_app", _FakeApp(channel))


# -- the periodic sweep reclaims what a dead worker left -----------------------


async def test_sweep_redrives_a_record_whose_lease_has_lapsed(monkeypatch, delivery_redis, store):
    """A worker took the lease and died before sending anything. Once that lease lapses
    the sweep re-drives the record and the answer finally goes out — the boot re-drive
    alone would have found the lease still live and given up for the life of the process.
    """
    channel = ScriptedSendChannel()
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-dead", "the answer"))
    # The dead worker's lease, taken 200s ago under a 120s lease: long lapsed.
    assert await store.claim_delivery("m-dead", time.time() - 200, "dead-worker", 120) == 1
    pass_delivery_lease(monkeypatch)

    await delivery_module.sweep_stalled_deliveries()
    await drain_spawned_deliveries()

    assert channel.sends == ["the answer"]
    assert (await stored_record(store, "m-dead")).delivery_status is DeliveryStatus.PROVISIONAL


async def test_sweep_leaves_another_workers_live_lease_alone(monkeypatch, delivery_redis, store):
    """Under the supported multi-worker deployment a lease found pending may be somebody
    else's send in flight. The sweep must not steal it."""
    channel = ScriptedSendChannel()
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-live", "the answer"))
    assert await store.claim_delivery("m-live", time.time(), "other-worker", 120) == 1
    pass_delivery_lease(monkeypatch)

    await delivery_module.sweep_stalled_deliveries()
    await drain_spawned_deliveries()

    assert channel.sends == []
    assert (await stored_record(store, "m-live")).delivery_status is DeliveryStatus.PENDING_DELIVERY
    assert delivery_claim(delivery_redis, "m-live")[0] == "other-worker"


async def _reply_minted(store: ConversationRecordStore, message_id: str) -> None:
    """A record written with its answer, as a session's reply is."""
    await create_record(store, answered_channel_record(message_id, "the answer"))


async def _late_answer_minted(store: ConversationRecordStore, message_id: str) -> None:
    """The answer of a message whose turn ran past the delivery lease, written now."""
    answered = answered_channel_record(message_id, "the answer")
    accepted_at = answered.created_at - store.settings.delivery_claim_lease_seconds - 60
    intake = {"delivery_status": DeliveryStatus.ACCEPTED, "answer_status": None, "answer": None}
    accepted = answered.model_copy(update={**intake, "created_at": accepted_at, "updated_at": accepted_at})
    await create_record(store, accepted, intake_token="turn-worker")
    assert await store.complete_turn(answered.model_copy(update={"created_at": accepted_at})) == 1


@pytest.mark.parametrize("mint", [_reply_minted, _late_answer_minted])
@pytest.mark.parametrize("recovery", [delivery_module.sweep_stalled_deliveries, delivery_module.redrive_pending])
async def test_a_record_a_pass_leaves_to_its_minting_worker_is_driven_by_a_sweep_once_the_lease_has_passed(
    monkeypatch, delivery_redis, store, recovery, mint
):
    """Its worker may still be on the way to its claim, so neither pass drives a record this young; where that
    worker died instead, a later sweep sends the answer."""
    channel = ScriptedSendChannel()
    _wire_channel(monkeypatch, channel)
    await mint(store, "m-minted")

    await recovery()
    await drain_spawned_deliveries()

    assert channel.sends == []
    assert delivery_claim(delivery_redis, "m-minted")[0] == ""
    assert (await stored_record(store, "m-minted")).delivery_status is DeliveryStatus.PENDING_DELIVERY

    pass_delivery_lease(monkeypatch)
    await delivery_module.sweep_stalled_deliveries()
    await drain_spawned_deliveries()

    assert channel.sends == ["the answer"]
    assert (await stored_record(store, "m-minted")).delivery_status is DeliveryStatus.PROVISIONAL


async def test_sweep_confirms_a_provisional_record_past_its_grace(monkeypatch, delivery_redis, store):
    """The worker that scheduled the fallback confirmation died holding it, so nothing in
    the process would ever close the record. The sweep does."""
    _wire_channel(monkeypatch, ScriptedSendChannel())
    await create_record(store, answered_channel_record("m-prov", "the answer"))
    # Sent a whole grace window (and a second) ago, so its grace has run out.
    sent_at = time.time() - ConversationsSettings().delivery_grace_seconds - 1
    await store.mark_provisional("m-prov", sent("out-1"), 1, sent_at, "tok", retention_ttl_seconds=RETENTION)

    await delivery_module.sweep_stalled_deliveries()
    await drain_spawned_deliveries()

    assert (await stored_record(store, "m-prov")).delivery_status is DeliveryStatus.DELIVERED


async def test_sweep_does_not_confirm_a_provisional_record_still_within_grace(monkeypatch, delivery_redis, store):
    _wire_channel(monkeypatch, ScriptedSendChannel())
    await create_record(store, answered_channel_record("m-young", "the answer"))
    await store.mark_provisional("m-young", sent("out-1"), 1, time.time(), "tok", retention_ttl_seconds=RETENTION)

    await delivery_module.sweep_stalled_deliveries()
    await drain_spawned_deliveries()

    assert (await stored_record(store, "m-young")).delivery_status is DeliveryStatus.PROVISIONAL


async def test_sweep_fails_a_record_that_has_spent_every_attempt(monkeypatch, delivery_redis, store):
    """A record no re-drive can finish must not be swept forever: once its attempts are
    spent it becomes a loud, retained ``failed`` instead."""
    channel = ScriptedSendChannel()
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-spent", "the answer"))
    for _ in range(ConversationsSettings().delivery_max_attempts):
        await store.bump_attempt("m-spent")
    pass_delivery_lease(monkeypatch)

    await delivery_module.sweep_stalled_deliveries()
    await drain_spawned_deliveries()

    assert channel.sends == []
    assert (await stored_record(store, "m-spent")).delivery_status is DeliveryStatus.FAILED


# -- the periodic loop drives both recovery passes -----------------------------


async def test_the_periodic_loop_runs_every_recovery_pass(monkeypatch):
    """A worker that dies and never reboots leaves its ``accepted`` records and its stale
    terminal-index members to a sibling's PERIODIC passes; a failing pass must not skip the
    rest, or a boot-only re-drive would hold those messages unanswered for every process."""
    ran: list[str] = []

    async def _broken_delivery_pass() -> None:
        ran.append("delivery")
        raise RuntimeError("this pass is broken")

    async def _intake_pass() -> None:
        ran.append("intake")

    async def _prune_pass(self, route_names, cursor=records_module.PRUNE_START):
        ran.append("prune")
        return cursor

    class _Routes(FakeManager):
        async def list_routes(self):
            return {"alpha": object()}, 0

    monkeypatch.setattr(delivery_module, "sweep_stalled_deliveries", _broken_delivery_pass)
    monkeypatch.setattr(turn_module, "redrive_accepted", _intake_pass)
    # The prune pass lists live routes first; stub the manager so it never reaches a real
    # redis and the pass is what runs, not a swallowed connection error.
    monkeypatch.setattr(delivery_module, "get_conversations_manager", _Routes)
    monkeypatch.setattr(records_module.ConversationRecordStore, "prune_expired_terminal_indexes", _prune_pass)

    loop = asyncio.create_task(delivery_sweep_module._sweep_loop(0.01))
    await poll_until(lambda: ran.count("prune") >= 2)
    loop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await loop

    # Every pass runs every tick, and a failing one does not skip the rest.
    assert ran[:6] == ["delivery", "intake", "prune", "delivery", "intake", "prune"]


async def test_the_prune_pass_is_handed_every_live_route_and_the_last_cursor(monkeypatch):
    """The pass reclaims the thread indexes of the routes it is HANDED and no others, so a
    wiring that passed an empty list would stay green while both indexes grew forever. The
    cursor it returns must come back to it, or every pass restarts at the head of the same
    index and the members behind it are never reached."""
    handed: list[tuple[list[str], records_module.PruneCursor]] = []
    stops = [records_module.PruneCursor("beta", 4, 9), records_module.PRUNE_START]

    async def _prune_pass(self, route_names, cursor=records_module.PRUNE_START):
        handed.append((list(route_names), cursor))
        return stops[len(handed) - 1]

    class _Routes(FakeManager):
        async def list_routes(self):
            return {"alpha": object(), "beta": object()}, 0

    monkeypatch.setattr(delivery_module, "get_conversations_manager", _Routes)
    monkeypatch.setattr(records_module.ConversationRecordStore, "prune_expired_terminal_indexes", _prune_pass)
    monkeypatch.setattr(delivery_sweep_module, "_prune_cursor", records_module.PRUNE_START)

    await delivery_sweep_module._prune_terminal_indexes()
    await delivery_sweep_module._prune_terminal_indexes()

    assert [routes for routes, _ in handed] == [["alpha", "beta"], ["alpha", "beta"]]
    # The second pass resumes exactly where the first stopped.
    assert [cursor for _, cursor in handed] == [records_module.PRUNE_START, records_module.PruneCursor("beta", 4, 9)]
    assert delivery_sweep_module._prune_cursor == records_module.PRUNE_START


async def test_starting_the_sweep_twice_cancels_the_first_task(monkeypatch):
    """A second start must cancel the task the first started, or two sweep loops run and
    every recovery pass fires twice a tick."""
    delivery_sweep_module.start_delivery_sweep()
    first = delivery_sweep_module._sweep_task
    assert first is not None
    assert not first.done()

    delivery_sweep_module.start_delivery_sweep()
    second = delivery_sweep_module._sweep_task
    assert second is not None
    assert second is not first
    with pytest.raises(asyncio.CancelledError):
        await first
    assert first.cancelled()

    await delivery_sweep_module.stop_delivery_sweep()
    assert second.cancelled()
    assert delivery_sweep_module._sweep_task is None


async def test_stopping_the_sweep_cancels_and_clears_it(monkeypatch):
    """Shutdown cancels the running sweep and clears the handle; a second stop is a no-op."""
    delivery_sweep_module.start_delivery_sweep()
    task = delivery_sweep_module._sweep_task
    assert task is not None

    await delivery_sweep_module.stop_delivery_sweep()
    assert task.cancelled()
    assert delivery_sweep_module._sweep_task is None
    await delivery_sweep_module.stop_delivery_sweep()  # nothing running: a clean no-op


async def test_sweep_moves_unrecoverable_row_to_failed(monkeypatch, delivery_redis, store):
    """A corrupt ``pending_delivery`` index member the sweep cannot parse is moved to the
    terminal ``failed`` state, so it leaves the pending scan for good and surfaces on the
    failed-delivery listing as an unreadable row — never re-skipped every pass."""
    _wire_channel(monkeypatch, ScriptedSendChannel())
    settings = ConversationsSettings()
    delivery_redis.seed_hash(
        settings.keyspace.record_key("bad"),
        {
            "data": "{not json",
            "delivery_status": "pending_delivery",
            "outbound_ids": "[]",
            "attempts": "0",
            "grace_deadline": "",
            "updated_at": "1",
        },
    )
    await delivery_redis.zadd(settings.keyspace.status_index_key("pending_delivery"), {"bad": float("inf")})

    await delivery_module.sweep_stalled_deliveries()
    await drain_spawned_deliveries()

    assert delivery_redis._hashes[settings.keyspace.record_key("bad")]["delivery_status"] == "failed"
    assert [w.message_id for w in await store.pending_work(due_only=False)] == []
    failed = await store.list_by_status(frozenset({DeliveryStatus.FAILED}))
    assert failed.items == []
    assert failed.unreadable == 1


# -- the provisional index is scored by grace deadline: the sweep reads only what is due --


async def _provisional(store: ConversationRecordStore, message_id: str, sent_at: float) -> None:
    await create_record(store, answered_channel_record(message_id, "the answer"))
    await store.mark_provisional(message_id, sent("out-1"), 1, sent_at, "tok", retention_ttl_seconds=RETENTION)


def _count_row_reads(delivery_redis: FakeRecordRedis) -> list[str]:
    reads: list[str] = []
    real = delivery_redis.hgetall

    async def hgetall(key: str) -> dict[str, str]:
        reads.append(key.rsplit(":", 1)[-1])
        return await real(key)

    delivery_redis.hgetall = hgetall  # type: ignore[method-assign]
    return reads


async def test_a_provisional_record_is_indexed_at_its_grace_deadline(delivery_redis, store):
    settings = ConversationsSettings()
    sent_at = time.time()
    await _provisional(store, "m-prov", sent_at)

    score = await delivery_redis.zscore(settings.keyspace.status_index_key(DeliveryStatus.PROVISIONAL.value), "m-prov")
    grace_deadline = float(delivery_redis._hashes[settings.keyspace.record_key("m-prov")]["grace_deadline"])
    assert score == pytest.approx(sent_at + settings.delivery_grace_seconds)
    assert score == grace_deadline


async def test_the_periodic_sweep_reads_only_the_due_provisional_records(monkeypatch, delivery_redis, store):
    _wire_channel(monkeypatch, ScriptedSendChannel())
    grace = ConversationsSettings().delivery_grace_seconds
    await _provisional(store, "m-due", time.time() - grace - 1)
    for index in range(3):
        await _provisional(store, f"m-young-{index}", time.time())
    reads = _count_row_reads(delivery_redis)

    await delivery_module.sweep_stalled_deliveries()
    await drain_spawned_deliveries()

    assert [read for read in reads if read.startswith("m-young")] == []
    assert (await stored_record(store, "m-due")).delivery_status is DeliveryStatus.DELIVERED
    for index in range(3):
        assert (await stored_record(store, f"m-young-{index}")).delivery_status is DeliveryStatus.PROVISIONAL


async def test_the_boot_redrive_reads_every_provisional_record_and_reschedules_the_young(
    monkeypatch, delivery_redis, store
):
    _wire_channel(monkeypatch, ScriptedSendChannel())
    grace = ConversationsSettings().delivery_grace_seconds
    await _provisional(store, "m-due", time.time() - grace - 1)
    await _provisional(store, "m-young", time.time())
    rescheduled: list[str] = []

    async def _record_reschedule(message_id: str, grace_seconds: float) -> None:
        rescheduled.append(message_id)

    monkeypatch.setattr(delivery_module, "_confirm_after_grace", _record_reschedule)
    reads = _count_row_reads(delivery_redis)

    await delivery_module.redrive_pending()
    await drain_spawned_deliveries()

    assert {"m-due", "m-young"} <= set(reads)
    assert rescheduled == ["m-young"]
    assert (await stored_record(store, "m-due")).delivery_status is DeliveryStatus.DELIVERED


async def test_a_provisional_member_indexed_without_its_deadline_refuses_the_boot_redrive(
    monkeypatch, delivery_redis, store
):
    _wire_channel(monkeypatch, ScriptedSendChannel())
    await _provisional(store, "m-old-layout", time.time())
    key = ConversationsSettings().keyspace.status_index_key(DeliveryStatus.PROVISIONAL.value)
    await delivery_redis.zadd(key, {"m-old-layout": float("inf")})

    with pytest.raises(ConversationsIndexLayoutError, match="m-old-layout"):
        await delivery_module.redrive_pending()


async def test_the_status_listing_lists_every_provisional_record(monkeypatch, delivery_redis, store):
    grace = ConversationsSettings().delivery_grace_seconds
    await _provisional(store, "m-due", time.time() - grace - 1)
    await _provisional(store, "m-young", time.time())

    listing = await store.list_by_status(frozenset({DeliveryStatus.PROVISIONAL}))

    assert sorted(record.message_id for record in listing.items) == ["m-due", "m-young"]
