"""Turn scheduling, exactly-once delivery, the delivery race, and intake-lease liveness."""

from __future__ import annotations

import asyncio
import contextvars
import time
import types

import pytest
from tai42_contract.conversations import (
    DeliveryReceipt,
)
from tai42_contract.tools import get_run_delivery_id, tool_call_frame
from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time, park_until, poll_until

from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import overlap as overlap_module
from tai42_skeleton.conversations.turn import redrive as redrive_module
from tai42_skeleton.conversations.turn import schedule as schedule_module

from .conftest import (
    RETENTION,
    BlockingTool,
    EchoTool,
    FakeChannel,
    FakeManager,
    _accepting_callback,
    _api_route,
    _channel_route,
    _intake_lease,
    _intake_lease_expiry,
    _settle,
    _store,
    _wire,
    _wire_tool,
    create_record,
    echo,
    record_is,
    sent,
    serve_tool,
)
from .delivery_harness import pass_delivery_lease
from .fake_record_redis import FakeRecordRedis
from .thread_records import client_record

_PROBE: contextvars.ContextVar[str] = contextvars.ContextVar("turn_probe", default="default")


class _RunContextProbeTool(EchoTool):
    """An echo tool that records the run-delivery id ambient while it runs (inside the turn's frame)."""

    def __init__(self, sink: dict) -> None:
        super().__init__()
        self._sink = sink

    async def answer(self, message: str) -> str:
        self._sink["minted"] = get_run_delivery_id()
        return await super().answer(message)


async def test_the_turn_task_runs_in_a_fresh_root_context(conversations_env, monkeypatch):
    # A turn is a NEW root of execution: scheduled from a caller carrying a run's context (a
    # ContextVar and an ambient RunDelivery from an outer frame), its task inherits none of it.
    # At the turn's start the caller var reads its default and no run delivery is ambient; the
    # turn then mints its OWN delivery id through its frame, distinct from the caller's.
    sink: dict = {}
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, _RunContextProbeTool(sink))

    at_start: dict = {}
    real_resolve = overlap_module.resolve_batch

    async def _capture_at_start(route, intake):
        at_start["probe"] = _PROBE.get()
        at_start["run_delivery"] = get_run_delivery_id()
        return await real_resolve(route, intake)

    monkeypatch.setattr(overlap_module, "resolve_batch", _capture_at_start)

    probe_token = _PROBE.set("caller-value")
    try:
        with tool_call_frame(name="caller_run"):
            caller_run_id = get_run_delivery_id()
            message_id = await intake_module.accept(
                "twilio",
                "+15550001111",
                "+15550002222",
                "+15550002222",
                "hi",
                "PID1",
                medium_message_id=None,
                reply_to_medium_message_id=None,
            )
    finally:
        _PROBE.reset(probe_token)
    await _settle()

    assert caller_run_id is not None
    assert at_start["probe"] == "default"  # the caller ContextVar did not leak into the turn task
    assert at_start["run_delivery"] is None  # no run delivery was ambient at the turn's start
    assert sink["minted"] is not None  # the turn minted its own id through its frame
    assert sink["minted"] != caller_run_id
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer == "echo: hi"


async def test_intake_resolution_runs_in_a_fresh_root_context(conversations_env, monkeypatch):
    # The stranded-intake resolution is a root too: spawned from a caller carrying a ContextVar,
    # its task reads the var's default rather than the caller's value.
    seen: dict = {}

    async def _capture(message_id: str) -> None:
        seen["probe"] = _PROBE.get()

    monkeypatch.setattr(redrive_module, "_resolve_stranded_intake", _capture)

    probe_token = _PROBE.set("caller-value")
    try:
        schedule_module._spawn_intake_resolution("some-record")
    finally:
        _PROBE.reset(probe_token)
    await _settle()

    assert seen["probe"] == "default"


async def test_record_delivery_status_confirms_provisional(conversations_env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_GRACE_SECONDS", "3600")  # keep it provisional
    caps_module._CAPS_CACHE.clear()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    _wire_tool(monkeypatch, echo)

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    # Let the turn + channel send run, but not the (1h) grace confirm.
    await poll_until(lambda: record_is(message_id, DeliveryStatus.PROVISIONAL))

    # A positive out-of-band receipt confirms it delivered.
    await delivery_module.record_delivery_status("twilio", "out-1", DeliveryReceipt.DELIVERED)
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.DELIVERED

    # An unknown outbound id is a loud lookup failure.
    with pytest.raises(LookupError):
        await delivery_module.record_delivery_status("twilio", "nope", DeliveryReceipt.DELIVERED)


async def test_a_receipt_with_no_conversations_store_names_no_record(monkeypatch):
    monkeypatch.delenv("CONVERSATIONS_REDIS_URL", raising=False)

    with pytest.raises(LookupError, match="no conversations store"):
        await delivery_module.record_delivery_status("twilio", "out-1", DeliveryReceipt.DELIVERED)


async def test_a_receipt_the_conversations_store_fails_on_raises_that_failure(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), FakeChannel())

    async def _down(*_args) -> None:
        raise ConnectionError("conversations redis down")

    monkeypatch.setattr(records_module.ConversationRecordStore, "signal_receipt", _down)

    with pytest.raises(ConnectionError, match="conversations redis down"):
        await delivery_module.record_delivery_status("twilio", "out-1", DeliveryReceipt.DELIVERED)


async def test_redrive_resumes_a_stranded_pending_record(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    # Simulate a record persisted before a crash: pending_delivery, never sent.
    now = time.time()

    record = ConversationRecord(
        message_id="stranded",
        route_name="line",
        door="channel:twilio",
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        our_identity="+15550001111",
        origin="client",
        inbound_text="ask stranded",
        answer_status="answered",
        answer="resumed",
        created_at=now,
        updated_at=now,
    )
    await create_record(_store(), record)
    pass_delivery_lease(monkeypatch)

    await delivery_module.redrive_pending()
    await _settle()

    assert channel.sends  # the stranded record was re-driven and sent
    got = await _store().get_record("stranded")
    assert got is not None
    assert got.delivery_status in (DeliveryStatus.PROVISIONAL, DeliveryStatus.DELIVERED)


def _answered_channel_record(message_id: str):
    """A channel record carrying its produced answer — the shape the delivery machine
    picks up, whatever state a test then moves it to."""

    now = time.time()
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door="channel:twilio",
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        our_identity="+15550001111",
        origin="client",
        inbound_text="ask already out",
        answer_status="answered",
        answer="already out",
        created_at=now,
        updated_at=now,
    )


def _set_grace_deadline(fake: FakeRecordRedis, message_id: str, deadline: float) -> None:
    fake._hashes[ConversationsSettings().keyspace.record_key(message_id)]["grace_deadline"] = str(deadline)


async def test_redrive_confirms_a_provisional_record_whose_grace_elapsed(conversations_env, monkeypatch):
    # Provisional with its grace already elapsed: boot confirms it and must NOT re-send
    # an answer the medium already took.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    store = _store()
    await create_record(store, _answered_channel_record("prov-elapsed"))
    await store.mark_provisional("prov-elapsed", sent("out-1"), 1, time.time(), "tok", retention_ttl_seconds=RETENTION)
    _set_grace_deadline(conversations_env, "prov-elapsed", time.time() - 1)

    await delivery_module.redrive_pending()
    await _settle()

    record = await store.get_record("prov-elapsed")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert channel.sends == []


async def test_redrive_reschedules_only_the_remaining_grace_of_a_provisional_record(conversations_env, monkeypatch):
    # Still inside its window: the fallback is rebuilt for what is LEFT of the grace,
    # not a fresh full window. Redrive reads a frozen clock so the deadline is
    # deterministically in the future when boot inspects the record, and the rescheduled
    # confirm sleeps only the ~50ms that is left — a full-window reschedule would not
    # confirm within ``_settle``.
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_GRACE_SECONDS", "3600")
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    store = _store()
    now = time.time()
    monkeypatch.setattr(delivery_module, "time", types.SimpleNamespace(time=lambda: now))
    await create_record(store, _answered_channel_record("prov-young"))
    await store.mark_provisional("prov-young", sent("out-1"), 1, now, "tok", retention_ttl_seconds=RETENTION)
    _set_grace_deadline(conversations_env, "prov-young", now + 0.05)

    await delivery_module.redrive_pending()
    still_provisional = await store.get_record("prov-young")
    assert still_provisional is not None
    assert still_provisional.delivery_status is DeliveryStatus.PROVISIONAL

    await _settle()

    record = await store.get_record("prov-young")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert channel.sends == []


async def test_redrive_races_executor_delivers_once(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    posted: list = []

    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback(posted))
    now = time.time()

    record = ConversationRecord(
        message_id="race",
        route_name="chat",
        door="api:conversations-messages",
        thread_id="bridge:chat:user-7",
        client_address="user-7",
        callback_url="https://cb.example/x",
        caller_principal="alice",
        origin="client",
        inbound_text="ask once",
        answer_status="answered",
        answer="once",
        created_at=now,
        updated_at=now,
    )
    await create_record(_store(), record)

    # Hold BOTH workers at the claim so each reads the record before either writes a
    # lease; the loser must find a live lease and send nothing.
    at_the_claim = asyncio.Barrier(2)
    claim_delivery = records_module.ConversationRecordStore.claim_delivery

    async def _claim_together(self, message_id, now_, token, lease_seconds):
        await asyncio.wait_for(at_the_claim.wait(), WAIT_TIMEOUT_S)
        return await claim_delivery(self, message_id, now_, token, lease_seconds)

    monkeypatch.setattr(records_module.ConversationRecordStore, "claim_delivery", _claim_together)

    # A re-drive and a direct executor race the same record; the atomic claim lets exactly
    # one deliver.
    await asyncio.gather(delivery_module.deliver("race"), delivery_module.deliver("race"))
    await _settle()

    assert len(posted) == 1
    delivered = await _store().get_record("race")
    assert delivered is not None
    assert delivered.delivery_status is DeliveryStatus.DELIVERED


async def test_the_wait_paths_claim_locks_out_a_racing_callback_delivery(conversations_env, monkeypatch):
    # The wait path is held between taking its claim and writing the terminal state —
    # the window where only the lease stands between the record and a second delivery.
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    posted: list = []

    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback(posted))
    now = time.time()

    await create_record(
        _store(),
        ConversationRecord(
            message_id="wait-race",
            route_name="chat",
            door="api:conversations-messages",
            thread_id="bridge:chat:user-7",
            client_address="user-7",
            callback_url="https://cb.example/x",
            caller_principal="alice",
            origin="client",
            inbound_text="ask once",
            answer_status="answered",
            answer="once",
            created_at=now,
            updated_at=now,
        ),
    )

    claimed = asyncio.Event()
    finish = asyncio.Event()
    mark_delivered = records_module.ConversationRecordStore.mark_delivered

    async def _hold_after_the_claim(self, message_id, outbound_ids, attempts, now_, token, *, retention_ttl_seconds):
        claimed.set()
        await park_until(finish)
        return await mark_delivered(
            self, message_id, outbound_ids, attempts, now_, token, retention_ttl_seconds=retention_ttl_seconds
        )

    monkeypatch.setattr(records_module.ConversationRecordStore, "mark_delivered", _hold_after_the_claim)

    waiter = asyncio.create_task(delivery_module.mark_wait_delivered("wait-race", "chat"))
    await asyncio.wait_for(claimed.wait(), WAIT_TIMEOUT_S)
    held = await _store().get_record("wait-race")
    assert held is not None
    assert held.delivery_status is DeliveryStatus.PENDING_DELIVERY  # nothing terminal yet

    await delivery_module.deliver("wait-race")
    assert posted == []  # the live lease refused the callback

    finish.set()
    assert await waiter is True
    record = await _store().get_record("wait-race")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert posted == []


async def test_a_boot_redrive_leaves_a_live_peers_in_flight_turn_alone(conversations_env, monkeypatch):
    # The supported multi-worker shape: a sibling worker boots while this one is mid-turn.
    # The record's intake lease is LIVE, so the re-drive must not terminally fail a message
    # that is being answered correctly.
    agent = BlockingTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)
    store = _store()

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await asyncio.wait_for(agent.entered.wait(), WAIT_TIMEOUT_S)

    await redrive_module.redrive_accepted()
    await asyncio.sleep(0)

    # Still at intake, and nothing was sent: the live turn was left to the worker running it.
    mid_turn = await store.get_record(message_id)
    assert mid_turn is not None
    assert mid_turn.delivery_status is DeliveryStatus.ACCEPTED
    assert channel.sends == []

    agent.release.set()
    await _settle()

    # ...and the real answer is the one the client gets.
    record = await store.get_record(message_id)
    assert record is not None
    assert record.answer == "echo: hi"
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert [n.message for n in channel.sends] == ["echo: hi"]


@in_virtual_time
async def test_a_running_turn_refreshes_its_intake_lease_past_the_original_expiry(conversations_env, monkeypatch):
    # A turn longer than one lease stays live only because it heartbeats: without the
    # refresh its lease lapses and the next boot reaps it mid-flight.
    monkeypatch.setenv("CONVERSATIONS_INTAKE_CLAIM_LEASE_SECONDS", "2")
    monkeypatch.setenv("CONVERSATIONS_INTAKE_CLAIM_REFRESH_SECONDS", "1")
    agent = BlockingTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)
    store = _store()

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await asyncio.wait_for(agent.entered.wait(), WAIT_TIMEOUT_S)
    at_accept = await _intake_lease_expiry(conversations_env, message_id)

    # Past the lease the accept wrote: the beats at 1 s and 2 s each re-took it for 2 s more.
    await asyncio.sleep(2.3)
    assert await _intake_lease_expiry(conversations_env, message_id) == pytest.approx(at_accept + 2, abs=0.001)

    await redrive_module.redrive_accepted()
    await asyncio.sleep(0)
    mid_turn = await store.get_record(message_id)
    assert mid_turn is not None
    assert mid_turn.delivery_status is DeliveryStatus.ACCEPTED
    assert channel.sends == []

    agent.release.set()
    await _settle()
    record = await store.get_record(message_id)
    assert record is not None
    assert record.answer == "echo: hi"
    # The lease is released with the outcome, not left behind on the record.
    assert await _intake_lease(conversations_env, message_id) == ""


@in_virtual_time
async def test_a_turn_queued_behind_the_caps_keeps_its_intake_lease_live(conversations_env, monkeypatch):
    # A turn waiting on the per-thread FIFO or the global ceiling has not started yet but is
    # every bit as owned as a running one. Its lease must heartbeat while it waits, or a
    # busy worker's own backlog is reaped out from under it and answered with an error.
    monkeypatch.setenv("CONVERSATIONS_INTAKE_CLAIM_LEASE_SECONDS", "2")
    monkeypatch.setenv("CONVERSATIONS_INTAKE_CLAIM_REFRESH_SECONDS", "1")
    agent = BlockingTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)
    store = _store()

    running = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "one",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await asyncio.wait_for(agent.entered.wait(), WAIT_TIMEOUT_S)
    # Same address, so the second message queues behind the first on the thread's FIFO.
    queued = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "two",
        "PID2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    assert agent.calls == ["one"]
    at_accept = {
        message_id: await _intake_lease_expiry(conversations_env, message_id) for message_id in (running, queued)
    }

    # Past the lease the accept wrote: the beats at 1 s and 2 s each re-took it for 2 s more.
    await asyncio.sleep(2.3)
    for message_id in (running, queued):
        assert await _intake_lease_expiry(conversations_env, message_id) == pytest.approx(
            at_accept[message_id] + 2, abs=0.001
        )
    await redrive_module.redrive_accepted()
    await asyncio.sleep(0)

    for message_id in (running, queued):
        record = await store.get_record(message_id)
        assert record is not None
        assert record.delivery_status is DeliveryStatus.ACCEPTED
    assert channel.sends == []

    agent.release.set()
    await _settle()

    assert agent.calls == ["one", "two"]
    assert sorted(n.message for n in channel.sends) == ["echo: one", "echo: two"]


@pytest.mark.parametrize("taken", [True, False])
async def test_the_turn_s_end_stops_the_working_sign_but_of_a_message_a_session_took(
    conversations_env, monkeypatch, taken
):
    stopped: list[str] = []
    monkeypatch.setattr(schedule_module.working_signal, "stop", stopped.append)
    target = ("session", "s-1") if taken else ("tool", "echo")
    record = client_record("m-1", 1.0, status="silent", target=target, target_action="none", reply_pending=True)
    completed: asyncio.Future[ConversationRecord] = asyncio.get_running_loop().create_future()
    completed.set_result(record)

    schedule_module._spawn_delivery_on_success(completed, "m-1")

    assert stopped == ([] if taken else ["m-1"])
