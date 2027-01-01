"""The ``conversations_delivery_status_changed`` platform event: a recorded outgoing message landed.

The record store fires the event once per write that lands a record in ``provisional`` or a terminal
status, with the record as that write left it; a hop on the way (``accepted``, ``pending_delivery``,
``sending``), a write that lost its lease and a deduped create fire nothing. Every door an outgoing
message leaves through ends in one of those writes, so each is covered by the store. A hooks-manager
fault or a fault reading the row back is logged and leaves the write's return code as it was. Every
store here runs its real scripts on ``fakeredis``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tai42_contract.channels import ChannelDeliveryError, ChannelNotification
from tai42_contract.conversations import DeliveryReceipt
from tai42_contract.interactions import PARK_COMPLETION_SUCCEEDED

from tai42_skeleton.channels import notify as notify_module
from tai42_skeleton.channels.notify import notify_user
from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations.delivery_events import (
    ANNOUNCED_STATUSES,
    DELIVERY_STATUS_CHANGED_EVENT_TOPIC,
    unreadable_payload,
)
from tai42_skeleton.conversations.models import TERMINAL_STATUSES, ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.record_scripts import _F_DATA
from tai42_skeleton.conversations.send_models import AskReply, AskSend
from tai42_skeleton.conversations.thread_ids import person_thread_id, route_thread_id
from tai42_skeleton.conversations.turn.completion_delivery import deliver_tool_completion
from tai42_skeleton.conversations.turn.routing import _masks_reply
from tai42_skeleton.hooks import manager_reach
from tai42_skeleton.runs.chokepoint import delivery_fire

from .._fakes.conversation_delivery import serve_delivery_app, spawn_deliveries_by
from .conftest import (
    RETENTION,
    FakeChannel,
    LuaEnv,
    _api_route,
    _api_route_no_callback,
    _channel_route,
    _FakeApp,
    create_record,
    past_deadline,
    send_records,
    sent,
    standing_person,
)
from .test_send_route_delete import _ENDS
from .test_send_route_delete import _send as _send_ending

# Every ``notify_user`` send also writes the in-app notifications feed; a route is deleted by its owner.
pytestmark = pytest.mark.usefixtures("sink_redis", "ownership_gate_off")

_IDENTITY = "+15550001111"
_ADDRESS = "+15550002222"
_TOKEN = "worker-1"
_PAYLOAD_KEYS = {
    "message_id",
    "thread_id",
    "person_id",
    "route_name",
    "door",
    "channel",
    "our_identity",
    "client_address",
    "origin",
    "sent_by",
    "turn_message_id",
    "inbound_kind",
    "status",
    "provider_message_ids",
    "error",
}


class _RecordingHooksManager:
    def __init__(self) -> None:
        self.events: list[SimpleNamespace] = []

    async def on_event(self, topic, payload, *, tool_kwargs_override=None, about=None):
        self.events.append(SimpleNamespace(topic=topic, payload=payload))

    def landed(self, message_id: str | None = None) -> list[dict]:
        """Every delivery-status payload fired, or only those of ``message_id``."""
        return [
            event.payload
            for event in self.events
            if event.topic == DELIVERY_STATUS_CHANGED_EVENT_TOPIC
            and (message_id is None or event.payload["message_id"] == message_id)
        ]

    def statuses(self, message_id: str) -> list[str]:
        return [payload["status"] for payload in self.landed(message_id)]


class _FailingHooksManager:
    def __init__(self) -> None:
        self.calls = 0

    async def on_event(self, topic, payload, *, tool_kwargs_override=None, about=None):
        self.calls += 1
        raise RuntimeError("hooks backend unreachable")


@pytest.fixture
def hooks(monkeypatch) -> _RecordingHooksManager:
    recording = _RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: recording)
    return recording


@pytest.fixture(autouse=True)
def spawned(monkeypatch):
    """Collect what the delivery machine spawns (deliveries, grace confirmations) instead of running it."""
    coros: list = []
    spawn_deliveries_by(monkeypatch, coros.append)
    yield coros
    for coro in coros:
        coro.close()


@pytest.fixture
def channel(monkeypatch) -> FakeChannel:
    """The ``twilio`` channel both the reply door and the send door resolve."""
    installed = FakeChannel()
    serve_delivery_app(monkeypatch, _FakeApp(installed))
    monkeypatch.setattr(notify_module, "resolve_channel", lambda name: installed)
    return installed


def _reply(message_id: str = "m-1", **update) -> ConversationRecord:
    """A channel-door client record carrying its answer, waiting for delivery."""
    now = time.time()
    fields: dict = {
        "message_id": message_id,
        "route_name": "line",
        "door": "channel:twilio",
        "thread_id": route_thread_id("line", _ADDRESS),
        "client_address": _ADDRESS,
        "our_identity": _IDENTITY,
        "origin": "client",
        "inbound_text": "hi",
        "answer_status": "answered",
        "answer": "hello",
        "created_at": now,
        "updated_at": now,
    }
    fields.update(update)
    return ConversationRecord(**fields)


def _answerless(message_id: str, status: DeliveryStatus, **update) -> ConversationRecord:
    """A channel-door record whose outcome rides ``delivery_status`` alone (silent, shed, merged, superseded)."""
    return _reply(message_id, delivery_status=status, answer_status=None, answer=None, **update)


def _intake(message_id: str) -> ConversationRecord:
    """A channel-door client record at intake, holding the worker's intake lease once created."""
    return _reply(message_id, delivery_status=DeliveryStatus.ACCEPTED, answer_status=None, answer=None)


def _api_reply(message_id: str, *, callback: bool) -> ConversationRecord:
    now = time.time()
    return ConversationRecord(
        message_id=message_id,
        route_name="chat",
        door="api:conversations-messages",
        thread_id="bridge:chat:alice/user-7",
        client_address="alice/user-7",
        caller_principal="alice",
        callback_url="https://cb.example/x" if callback else None,
        origin="client",
        inbound_text="hi",
        answer_status="answered",
        answer="hello",
        created_at=now,
        updated_at=now,
    )


async def _claimed(lua_env: LuaEnv, record: ConversationRecord) -> None:
    await create_record(lua_env.store, record)
    assert await lua_env.store.claim_delivery(record.message_id, time.time(), _TOKEN, 60) == 1


async def _provisional(lua_env: LuaEnv, record: ConversationRecord) -> None:
    await _claimed(lua_env, record)
    assert (
        await lua_env.store.mark_provisional(
            record.message_id, sent("w-1"), 1, time.time(), _TOKEN, retention_ttl_seconds=RETENTION
        )
        == 1
    )


def test_the_topic_name_is_the_documented_one():
    assert DELIVERY_STATUS_CHANGED_EVENT_TOPIC == "conversations_delivery_status_changed"


def test_the_announced_statuses_are_the_acceptance_and_every_terminal():
    assert TERMINAL_STATUSES | {DeliveryStatus.PROVISIONAL} == ANNOUNCED_STATUSES
    assert not {DeliveryStatus.ACCEPTED, DeliveryStatus.PENDING_DELIVERY, DeliveryStatus.SENDING} & ANNOUNCED_STATUSES


# -- the reply's acceptance and its receipt --------------------------------------


async def test_a_medium_accepted_reply_fires_provisional_once(lua_env, hooks):
    await _provisional(lua_env, _reply("m-1"))

    [payload] = hooks.landed()
    assert set(payload) == _PAYLOAD_KEYS
    assert payload == {
        "message_id": "m-1",
        "thread_id": route_thread_id("line", _ADDRESS),
        "person_id": None,
        "route_name": "line",
        "door": "channel:twilio",
        "channel": "twilio",
        "our_identity": _IDENTITY,
        "client_address": _ADDRESS,
        "origin": "client",
        "sent_by": None,
        "turn_message_id": "m-1",
        "inbound_kind": "message",
        "status": "provisional",
        "provider_message_ids": ["w-1"],
        "error": None,
    }


@pytest.mark.parametrize(
    ("receipt", "code", "status"),
    [(DeliveryReceipt.DELIVERED, 2, "delivered"), (DeliveryReceipt.FAILED, 3, "failed")],
)
async def test_a_receipt_taken_during_the_send_fires_the_status_it_settled_on_acceptance(
    receipt, code, status, lua_env, hooks
):
    await _claimed(lua_env, _reply("m-1"))
    assert await lua_env.store.ingest_receipt("m-1", "w-1", receipt, time.time()) == 2
    assert hooks.landed() == []

    assert (
        await lua_env.store.mark_provisional(
            "m-1", sent("w-1"), 1, time.time(), _TOKEN, retention_ttl_seconds=RETENTION
        )
        == code
    )

    assert hooks.statuses("m-1") == [status]


async def test_a_grace_confirmation_fires_delivered(lua_env, hooks):
    await _provisional(lua_env, _reply("m-1"))

    assert await lua_env.store.confirm_after_grace("m-1", time.time()) == 1

    assert hooks.statuses("m-1") == ["provisional", "delivered"]


@pytest.mark.parametrize(
    ("receipt", "status"), [(DeliveryReceipt.DELIVERED, "delivered"), (DeliveryReceipt.FAILED, "failed")]
)
async def test_a_receipt_fires_the_status_it_settled(receipt, status, lua_env, hooks):
    await _provisional(lua_env, _reply("m-1"))

    assert await lua_env.store.ingest_receipt("m-1", "w-1", receipt, time.time()) == 1
    assert await lua_env.store.ingest_receipt("m-1", "w-1", receipt, time.time()) == 0

    assert hooks.statuses("m-1") == ["provisional", status]


def _after_script(lua_env: LuaEnv, monkeypatch, marker: str, step) -> None:
    """Run ``step`` right after the store's script ``marker`` returns, before its caller goes on."""
    real_eval = lua_env.redis.eval

    async def _eval(script, numkeys, *keys_and_args):
        reply = await real_eval(script, numkeys, *keys_and_args)
        if f"-- {marker}\n" in script:
            await step()
        return reply

    monkeypatch.setattr(lua_env.redis, "eval", _eval)


async def test_a_receipt_landing_right_after_the_acceptance_fires_each_status_once(lua_env, hooks, monkeypatch):
    await _claimed(lua_env, _reply("m-1"))

    async def _receipt() -> None:
        assert await lua_env.store.ingest_receipt("m-1", "w-1", DeliveryReceipt.DELIVERED, time.time()) == 1

    _after_script(lua_env, monkeypatch, "conversations:record:provisional", _receipt)

    assert (
        await lua_env.store.mark_provisional(
            "m-1", sent("w-1"), 1, time.time(), _TOKEN, retention_ttl_seconds=RETENTION
        )
        == 1
    )

    assert sorted(hooks.statuses("m-1")) == ["delivered", "provisional"]


# -- a reply the channel door fails -----------------------------------------------


class _UnregisteredApp:
    class channels:
        @staticmethod
        def get(name):
            raise KeyError(name)


class _RefusingChannel(FakeChannel):
    async def notify(self, notification):
        self.sends.append(notification)
        raise ChannelDeliveryError("the medium refused the send", retryable=False)


async def _drive(lua_env: LuaEnv, monkeypatch, site: str) -> None:
    """Deliver ``m-1`` down the failing ``site``."""
    answer = "hello"
    if site == "precondition":
        serve_delivery_app(monkeypatch, _UnregisteredApp())
    elif site == "refused send":
        serve_delivery_app(monkeypatch, _FakeApp(_RefusingChannel()))
    else:
        serve_delivery_app(monkeypatch, _FakeApp(FakeChannel()))
    if site == "admission refusal":
        chunk = FakeChannel.max_message_chars
        assert chunk is not None
        answer = "a" * (chunk * (lua_env.store.settings.max_outbound_chunks + 1))
    await create_record(lua_env.store, _reply("m-1", answer=answer))
    if site == "attempts spent":
        for _ in range(lua_env.store.settings.delivery_max_attempts):
            await lua_env.store.bump_attempt("m-1")
    try:
        await delivery_module.deliver("m-1")
    except RuntimeError:
        assert site == "precondition"


@pytest.mark.parametrize("site", ["admission refusal", "precondition", "refused send", "attempts spent"])
async def test_a_refused_reply_fires_failed_once(site, lua_env, hooks, monkeypatch):
    await lua_env.manager.put_route(_channel_route())

    await _drive(lua_env, monkeypatch, site)

    record = await lua_env.store.get_record("m-1")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.FAILED
    [payload] = hooks.landed("m-1")
    assert payload["status"] == "failed"
    assert payload["error"] == record.error


async def test_an_operator_hand_send_fires_with_no_turn(lua_env, hooks, channel):
    await lua_env.manager.put_route(_channel_route())
    await create_record(
        lua_env.store,
        _reply("h-1", origin="operator", operator_send=True, caller_principal="op-1", inbound_text=""),
    )

    await delivery_module.deliver("h-1")

    [payload] = hooks.landed("h-1")
    assert payload["status"] == "provisional"
    assert payload["origin"] == "operator"
    assert payload["turn_message_id"] is None
    assert payload["provider_message_ids"] == ["out-1"]


async def test_deliver_reports_a_record_that_is_gone_as_not_there(lua_env):
    assert await delivery_module.deliver("no-such-record") is False


async def test_deliver_reports_a_record_already_sent_as_there(lua_env, hooks, channel):
    await lua_env.manager.put_route(_channel_route())
    await create_record(lua_env.store, _reply("m-1"))
    assert await delivery_module.deliver("m-1") is True

    assert await delivery_module.deliver("m-1") is True

    assert len(channel.sends) == 1


# -- the api door -------------------------------------------------------------------


async def test_an_api_door_reply_fires_delivered(lua_env, hooks, monkeypatch):
    async def _ok(*args, **kwargs):
        return 200

    monkeypatch.setattr(delivery_api_module, "_post_callback", _ok)
    await lua_env.manager.put_route(_api_route("chat"))
    await create_record(lua_env.store, _api_reply("m-poll", callback=False), route=_api_route_no_callback("chat"))
    await create_record(lua_env.store, _api_reply("m-callback", callback=True))
    await create_record(lua_env.store, _api_reply("m-wait", callback=True))

    await delivery_module.deliver("m-poll")
    await delivery_module.deliver("m-callback")
    assert await delivery_module.mark_wait_delivered("m-wait", "chat") is True

    for message_id in ("m-poll", "m-callback", "m-wait"):
        [payload] = hooks.landed(message_id)
        assert payload["status"] == "delivered"
        assert payload["door"] == "api:conversations-messages"
        assert payload["provider_message_ids"] == []


async def test_an_api_door_reply_with_no_route_fires_failed(lua_env, hooks):
    await create_record(lua_env.store, _api_reply("m-1", callback=True), route=_api_route("chat"))

    await delivery_module.deliver("m-1")

    assert hooks.statuses("m-1") == ["failed"]


# -- sends outside a turn's reply ------------------------------------------------------


@pytest.mark.parametrize("delete", [False, True], ids=["route standing", "route deleted"])
@pytest.mark.parametrize(("end", "status"), _ENDS)
async def test_a_send_record_fires_at_its_end(end, status, delete, lua_env, hooks, monkeypatch):
    await lua_env.manager.put_route(_channel_route())

    record = await _send_ending(lua_env, monkeypatch, end, delete=delete)

    [payload] = hooks.landed(record.message_id)
    assert payload["status"] == status.value
    assert payload["origin"] == "send"
    assert payload["sent_by"] == "notify"
    assert payload["turn_message_id"] is None
    assert payload["error"] == record.error


async def test_a_send_record_end_that_finds_it_already_ended_fires_nothing(lua_env, hooks, channel):
    await lua_env.manager.put_route(_channel_route())
    await notify_user(ChannelNotification(message="hello", recipient=_ADDRESS), channel="twilio")
    [record] = await send_records(lua_env)
    hooks.events.clear()

    placement = await lua_env.store.end_send_record(record, status=DeliveryStatus.FAILED, error="late")

    assert placement.code == -2
    assert hooks.landed() == []


async def test_a_send_record_past_its_settle_deadline_fires_outcome_unknown(lua_env, hooks):
    route = _channel_route()
    await lua_env.manager.put_route(route)
    record = _ask_send("s-1")
    await lua_env.store.begin_send_record(record, route=route, settle_deadline=time.time() + 60)
    await past_deadline(lua_env, "s-1")

    [settled] = await lua_env.store.settle_due_sends()

    assert settled.placement.code == 1
    assert hooks.statuses("s-1") == ["outcome_unknown"]


def _ask_send(message_id: str) -> ConversationRecord:
    now = time.time()
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door="channel:twilio",
        thread_id=route_thread_id("line", _ADDRESS),
        client_address=_ADDRESS,
        our_identity=_IDENTITY,
        origin="send",
        sent_by="ask",
        inbound_text="",
        answer_status="answered",
        answer="proceed?",
        delivery_status=DeliveryStatus.SENDING,
        ask=AskSend(interaction_id="i-1", answer_format="text", sensitive=False, attempts=1),
        created_at=now,
        updated_at=now,
    )


async def test_an_ask_reply_that_rescues_a_failed_ask_fires_delivered(lua_env, hooks):
    route = _channel_route()
    await lua_env.manager.put_route(route)
    record = _ask_send("s-ask")
    await lua_env.store.begin_send_record(record, route=route, settle_deadline=time.time() + 60)
    assert (await lua_env.store.end_send_record(record, status=DeliveryStatus.FAILED, error="refused")).code == 1
    reply = AskReply(answer="yes", medium_message_id="reply-mid-1", answered_at=datetime.now(UTC))

    assert (await lua_env.store.record_ask_reply("i-1", reply, _masks_reply))[:2] == ("recorded", "s-ask")
    assert hooks.statuses("s-ask") == ["failed", "delivered"]

    await lua_env.store.record_ask_reply("i-1", reply, _masks_reply)
    assert hooks.statuses("s-ask") == ["failed", "delivered"]


async def test_an_ask_reply_landing_right_after_a_failed_end_fires_each_status_once(lua_env, hooks, monkeypatch):
    route = _channel_route()
    await lua_env.manager.put_route(route)
    record = _ask_send("s-ask")
    await lua_env.store.begin_send_record(record, route=route, settle_deadline=time.time() + 60)
    reply = AskReply(answer="yes", medium_message_id="reply-mid-1", answered_at=datetime.now(UTC))

    async def _ask_reply() -> None:
        assert (await lua_env.store.record_ask_reply("i-1", reply, _masks_reply))[:2] == ("recorded", "s-ask")

    _after_script(lua_env, monkeypatch, "conversations:record:end_send", _ask_reply)

    assert (await lua_env.store.end_send_record(record, status=DeliveryStatus.FAILED, error="refused")).code == 1

    assert sorted(hooks.statuses("s-ask")) == ["delivered", "failed"]


async def test_an_unrecorded_send_fires_nothing(lua_env, hooks, channel):
    assert await notify_user(ChannelNotification(message="hello", recipient=_ADDRESS), channel="twilio") == ["out-1"]

    assert await send_records(lua_env) == []
    assert hooks.landed() == []


async def test_with_no_conversations_store_a_send_fires_nothing(no_store, hooks, channel):
    assert await notify_user(ChannelNotification(message="hello", recipient=_ADDRESS), channel="twilio") == ["out-1"]

    assert hooks.landed() == []


# -- outcomes that land without a send ----------------------------------------------------


async def test_an_unreadable_row_fires_with_its_id_and_status_alone(lua_env, hooks):
    await create_record(lua_env.store, _reply("m-1"))
    await lua_env.redis.hset(lua_env.store.settings.keyspace.record_key("m-1"), _F_DATA, "{not json")

    assert await lua_env.store.mark_unreadable("m-1", time.time()) == 1

    assert hooks.landed() == [unreadable_payload("m-1", "failed")]
    [payload] = hooks.landed()
    assert set(payload) == _PAYLOAD_KEYS
    assert [key for key, value in payload.items() if value is not None] == ["message_id", "status", "error"]


async def test_a_silent_turn_fires_silent(lua_env, hooks):
    await create_record(lua_env.store, _intake("m-1"), intake_token=_TOKEN)

    assert await lua_env.store.complete_silent(_answerless("m-1", DeliveryStatus.SILENT)) == 1

    assert hooks.statuses("m-1") == ["silent"]


@pytest.mark.parametrize(
    ("status", "transition"),
    [(DeliveryStatus.MERGED, "merge_record"), (DeliveryStatus.SUPERSEDED, "supersede_record")],
)
async def test_an_overlap_outcome_fires_its_terminal(status, transition, lua_env, hooks):
    await create_record(lua_env.store, _intake("m-1"), intake_token=_TOKEN)
    terminal = _answerless("m-1", status, successor_id="lead")

    assert await getattr(lua_env.store, transition)(terminal) == 1
    assert await getattr(lua_env.store, transition)(terminal) == 0

    assert hooks.statuses("m-1") == [status.value]


def _claim(lua_env: LuaEnv) -> str:
    return lua_env.store.settings.keyspace.dedupe_key("twilio", "in-1")


async def test_a_shed_intake_fires_shed(lua_env, hooks):
    await create_record(lua_env.store, _answerless("m-1", DeliveryStatus.SHED), claim_key=_claim(lua_env))

    assert hooks.statuses("m-1") == ["shed"]


async def test_a_deduped_create_fires_nothing(lua_env, hooks):
    await create_record(lua_env.store, _answerless("m-1", DeliveryStatus.SHED), claim_key=_claim(lua_env))

    owner = await create_record(lua_env.store, _answerless("m-2", DeliveryStatus.SHED), claim_key=_claim(lua_env))

    assert owner == "m-1"
    assert hooks.statuses("m-1") == ["shed"]
    assert hooks.landed("m-2") == []


async def test_a_completion_record_fires_with_the_turn_it_answers(lua_env, hooks, channel, spawned):
    await lua_env.manager.put_route(_channel_route())

    with delivery_fire("cmpl-1"):
        await deliver_tool_completion(
            thread_id=route_thread_id("line", _ADDRESS),
            route_name="line",
            client_address=_ADDRESS,
            message_id="t-1",
            inbound_kind="message",
            target_name="echo",
            result="here is your answer",
            completion_id="cmpl-1",
            status=PARK_COMPLETION_SUCCEEDED,
        )
    deliveries = list(spawned)
    spawned.clear()
    await asyncio.gather(*deliveries)

    [payload] = hooks.landed("cmpl-1")
    assert payload["status"] == "provisional"
    assert payload["origin"] == "operator"
    assert payload["turn_message_id"] == "t-1"


# -- writes that land nothing -----------------------------------------------------------------


async def test_a_lost_lease_fires_nothing(lua_env, hooks):
    await _claimed(lua_env, _reply("m-1"))

    assert (
        await lua_env.store.mark_delivered(
            "m-1", sent("w-1"), 1, time.time(), "another-worker", retention_ttl_seconds=RETENTION
        )
        == -3
    )

    assert hooks.landed() == []


async def test_an_internal_hop_fires_nothing(lua_env, hooks):
    await create_record(lua_env.store, _intake("m-1"), intake_token=_TOKEN)
    assert await lua_env.store.complete_turn(_reply("m-1")) == 1
    assert await lua_env.store.claim_delivery("m-1", time.time(), _TOKEN, 60) == 1
    await lua_env.store.bump_attempt("m-1")

    assert hooks.landed() == []


# -- faults around the event ---------------------------------------------------------------------


def _warnings(caplog, logger_name: str) -> list[logging.LogRecord]:
    return [entry for entry in caplog.records if entry.levelno == logging.WARNING and entry.name == logger_name]


async def test_a_hooks_manager_fault_leaves_the_record_as_written(lua_env, monkeypatch, caplog):
    failing = _FailingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: failing)
    await _claimed(lua_env, _reply("m-1"))

    with caplog.at_level(logging.WARNING):
        assert (
            await lua_env.store.mark_provisional(
                "m-1", sent("w-1"), 1, time.time(), _TOKEN, retention_ttl_seconds=RETENTION
            )
            == 1
        )

    record = await lua_env.store.get_record("m-1")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert failing.calls == 1
    [warning] = _warnings(caplog, "tai42_skeleton.hooks.platform_events")
    assert DELIVERY_STATUS_CHANGED_EVENT_TOPIC in warning.getMessage()
    assert "m-1" in warning.getMessage()


# -- the payload's person ----------------------------------------------------------------------


async def test_a_person_thread_names_its_person_and_a_route_thread_none(lua_env, hooks):
    await lua_env.seed_person(standing_person("p-1", "line"))
    await create_record(lua_env.store, _answerless("m-person", DeliveryStatus.SHED, thread_id=person_thread_id("p-1")))
    await create_record(lua_env.store, _answerless("m-route", DeliveryStatus.SHED))

    [person] = hooks.landed("m-person")
    [route] = hooks.landed("m-route")
    assert person["person_id"] == "p-1"
    assert person["thread_id"] == person_thread_id("p-1")
    assert route["person_id"] is None
