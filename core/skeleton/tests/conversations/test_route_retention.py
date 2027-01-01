"""A route's own answer retention, and its own cap on an answer's messages, at every write that lives by them.

The stores run the real script text on ``fakeredis[lua]`` behind the real manager. Each case runs on a route that
sets its own value, on one that sets none, and where it matters on one that is gone.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.channels import SendOutcome
from tai42_contract.conversations import ConversationRoute, DeliveryReceipt, Person, PersonAddress

from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import delivery_sweep as delivery_sweep_module
from tai42_skeleton.conversations.mode import effective_mode
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.record_scripts import _F_DATA
from tai42_skeleton.conversations.records import PRUNE_START
from tai42_skeleton.conversations.send_models import AskReply, AskSend, SentMessage
from tai42_skeleton.conversations.thread_ids import person_thread_id, route_thread_id
from tai42_skeleton.conversations.turn.routing import _masks_reply
from tai42_skeleton.interactions import callback_claim

from .._fakes.conversation_delivery import serve_delivery_app
from .conftest import RETENTION, LuaEnv, _api_route, _channel_route, _FakeApp, create_record, past_deadline, sent
from .delivery_harness import (
    CHUNK_CHARS,
    ScriptedSendChannel,
    delivery_settings_env,
    leftover_deliveries_cancelled,
    no_grace_timers,
)

pytestmark = pytest.mark.usefixtures(
    delivery_settings_env.__name__,
    no_grace_timers.__name__,
    leftover_deliveries_cancelled.__name__,
)

_IDENTITY = "+15550001111"
_ADDRESS = "+15550002222"
_OWN = 500

#: The route's own retention, and how long what it holds is kept.
_BOTH = pytest.mark.parametrize(("own", "kept"), [(_OWN, _OWN), (2 * RETENTION, 2 * RETENTION), (None, RETENTION)])


def _record(message_id: str = "m-1", **update: Any) -> ConversationRecord:
    now = time.time()
    fields: dict[str, Any] = {
        "message_id": message_id,
        "route_name": "line",
        "door": "channel:twilio",
        "thread_id": route_thread_id("line", _ADDRESS),
        "client_address": _ADDRESS,
        "our_identity": _IDENTITY,
        "origin": "client",
        "inbound_text": "ask",
        "answer_status": "answered",
        "answer": "noted",
        "created_at": now,
        "updated_at": now,
    }
    return ConversationRecord(**(fields | update))


def _intake(status: DeliveryStatus = DeliveryStatus.ACCEPTED, **update: Any) -> ConversationRecord:
    return _record(delivery_status=status, answer_status=None, answer=None, **update)


def _send(**update: Any) -> ConversationRecord:
    """An ask on its way out."""
    fields: dict[str, Any] = {
        "origin": "send",
        "sent_by": "ask",
        "inbound_text": "",
        "delivery_status": DeliveryStatus.SENDING,
        "ask": AskSend(interaction_id="i-1", answer_format="text", sensitive=False, attempts=1),
    }
    return _record(**(fields | update))


async def _kept_seconds(lua_env: LuaEnv, key: str) -> float:
    return await lua_env.redis.pttl(key) / 1000


async def _assert_row_kept(lua_env: LuaEnv, status: DeliveryStatus, kept: int, message_id: str = "m-1") -> None:
    """The row ended as ``status`` lives ``kept`` seconds, and its index member is swept at that moment."""
    keyspace = lua_env.store.settings.keyspace
    record = await lua_env.store.get_record(message_id)
    assert record is not None
    assert record.delivery_status is status
    assert await _kept_seconds(lua_env, keyspace.record_key(message_id)) == pytest.approx(kept, abs=30)
    score = await lua_env.redis.zscore(keyspace.status_index_key(status.value), message_id)
    assert score - time.time() == pytest.approx(kept, abs=30)


# -- the writes that end a record -----------------------------------------------------------


async def _created_silent(lua_env: LuaEnv, route: ConversationRoute) -> DeliveryStatus:
    await create_record(lua_env.store, _intake(DeliveryStatus.SILENT), route=route)
    return DeliveryStatus.SILENT


def _from_intake(status: DeliveryStatus) -> Callable[[LuaEnv, ConversationRoute], Awaitable[DeliveryStatus]]:
    async def _end(lua_env: LuaEnv, route: ConversationRoute) -> DeliveryStatus:
        await create_record(lua_env.store, _intake(), route=route, intake_token="tok")
        successor = None if status is DeliveryStatus.SILENT else "m-2"
        ended = _intake(status, successor_id=successor)
        write = lua_env.store.merge_record if status is DeliveryStatus.MERGED else lua_env.store.complete_record
        assert await write(ended) == 1
        return status

    return _end


async def _provisional(lua_env: LuaEnv, route: ConversationRoute) -> None:
    await create_record(lua_env.store, _record(), route=route)
    assert (
        await lua_env.store.mark_provisional("m-1", sent("w-1"), 1, time.time(), "tok", retention_ttl_seconds=RETENTION)
        == 1
    )


async def _receipt(lua_env: LuaEnv, route: ConversationRoute) -> DeliveryStatus:
    await _provisional(lua_env, route)
    assert await lua_env.store.ingest_receipt("m-1", "w-1", DeliveryReceipt.DELIVERED, time.time()) == 1
    return DeliveryStatus.DELIVERED


async def _grace(lua_env: LuaEnv, route: ConversationRoute) -> DeliveryStatus:
    await _provisional(lua_env, route)
    assert await lua_env.store.confirm_after_grace("m-1", time.time()) == 1
    return DeliveryStatus.DELIVERED


async def _inline_wait(lua_env: LuaEnv, route: ConversationRoute) -> DeliveryStatus:
    await create_record(lua_env.store, _record(), route=route)
    assert await delivery_module.mark_wait_delivered("m-1", "line")
    return DeliveryStatus.DELIVERED


async def _ended_send(lua_env: LuaEnv, route: ConversationRoute) -> DeliveryStatus:
    await lua_env.store.begin_send_record(_send(), route=route, settle_deadline=time.time() + 60)
    await lua_env.store.end_send_record(_send(), status=DeliveryStatus.FAILED, error="refused")
    return DeliveryStatus.FAILED


async def _settled_send(lua_env: LuaEnv, route: ConversationRoute) -> DeliveryStatus:
    await lua_env.store.begin_send_record(_send(), route=route, settle_deadline=time.time() + 60)
    await past_deadline(lua_env, "m-1")
    await lua_env.store.settle_due_sends()
    return DeliveryStatus.OUTCOME_UNKNOWN


async def _completed_send_already_reported(lua_env: LuaEnv, route: ConversationRoute) -> DeliveryStatus:
    await lua_env.store.begin_send_record(_send(), route=route, settle_deadline=time.time() + 60)
    await lua_env.store.signal_receipt("twilio", "w-1", DeliveryReceipt.DELIVERED)
    completed = _send(sends=[SentMessage(part=0, chars=3, provider_message_ids=["w-1"])])
    assert (await lua_env.store.complete_send_record(completed, route=route)).code == 1
    return DeliveryStatus.DELIVERED


async def _answered_ask(lua_env: LuaEnv, route: ConversationRoute) -> DeliveryStatus:
    record = _send()
    await lua_env.store.begin_send_record(record, route=route, settle_deadline=time.time() + 60)
    await lua_env.store.end_send_record(record, status=DeliveryStatus.FAILED, error="refused")
    await lua_env.redis.persist(lua_env.store.settings.keyspace.record_key("m-1"))
    reply = AskReply(answer="yes", medium_message_id="in-2", reply_to=None, answered_at=datetime.now(UTC))
    assert (await lua_env.store.record_ask_reply("i-1", reply, _masks_reply))[:2] == ("recorded", "m-1")
    return DeliveryStatus.DELIVERED


@pytest.mark.parametrize(
    "end",
    [
        pytest.param(_created_silent, id="created-terminal"),
        pytest.param(_from_intake(DeliveryStatus.SILENT), id="silent"),
        pytest.param(_from_intake(DeliveryStatus.MERGED), id="merged"),
        pytest.param(_from_intake(DeliveryStatus.SUPERSEDED), id="superseded"),
        pytest.param(_receipt, id="receipt"),
        pytest.param(_grace, id="grace"),
        pytest.param(_inline_wait, id="inline-wait"),
        pytest.param(_ended_send, id="send-ended"),
        pytest.param(_settled_send, id="send-settled"),
        pytest.param(_completed_send_already_reported, id="send-completed"),
        pytest.param(_answered_ask, id="ask-answered"),
    ],
)
@_BOTH
async def test_a_record_is_kept_by_its_route_s_retention_from_its_end(lua_env, end, own, kept) -> None:
    route = _channel_route(answer_retention_ttl_seconds=own)
    await lua_env.manager.put_route(route)

    status = await end(lua_env, route)

    await _assert_row_kept(lua_env, status, kept)


async def test_a_record_whose_route_is_gone_is_kept_by_the_installation_s_retention(lua_env) -> None:
    route = _channel_route(answer_retention_ttl_seconds=_OWN)
    await lua_env.manager.put_route(route)
    await _provisional(lua_env, route)
    await lua_env.manager.delete_route("line")

    assert await lua_env.store.ingest_receipt("m-1", "w-1", DeliveryReceipt.DELIVERED, time.time()) == 1

    await _assert_row_kept(lua_env, DeliveryStatus.DELIVERED, RETENTION)


async def test_a_record_whose_route_row_does_not_parse_still_ends_and_says_so(lua_env, caplog) -> None:
    route = _channel_route(answer_retention_ttl_seconds=_OWN)
    await lua_env.manager.put_route(route)
    await lua_env.store.begin_send_record(_send(), route=route, settle_deadline=time.time() + 60)
    await past_deadline(lua_env, "m-1")
    await lua_env.redis.set(lua_env.store.settings.keyspace.route_key("line"), "{not json")

    [settled] = await lua_env.store.settle_due_sends()

    assert settled.placement.code == 1
    await _assert_row_kept(lua_env, DeliveryStatus.OUTCOME_UNKNOWN, RETENTION)
    assert any("row of route 'line' does not parse" in message for message in caplog.messages)


async def test_a_row_that_does_not_parse_is_kept_by_the_installation_s_retention(lua_env) -> None:
    route = _channel_route(answer_retention_ttl_seconds=_OWN)
    await lua_env.manager.put_route(route)
    await _provisional(lua_env, route)
    key = lua_env.store.settings.keyspace.record_key("m-1")
    await lua_env.redis.hset(key, _F_DATA, "{not json")

    assert await lua_env.store.mark_unreadable("m-1", time.time()) == 1

    assert await _kept_seconds(lua_env, key) == pytest.approx(RETENTION, abs=30)


# -- a delivery -----------------------------------------------------------------------------


class _WatchedChannel(ScriptedSendChannel):
    """Reads how long the send ledger is kept while the second message goes out."""

    def __init__(self, lua_env: LuaEnv, **script: Any) -> None:
        super().__init__("w", **script)
        self._lua_env = lua_env
        self.ledger_kept: float | None = None

    async def notify(self, notification: Any) -> SendOutcome:
        if len(self.sends) == 1:
            key = self._lua_env.store.settings.keyspace.chunk_ledger_key("m-1")
            self.ledger_kept = await _kept_seconds(self._lua_env, key)
        return await super().notify(notification)


@_BOTH
async def test_a_reply_s_ledger_and_message_ids_are_kept_by_its_route_s_retention(
    lua_env, monkeypatch, own, kept
) -> None:
    route = _channel_route(answer_retention_ttl_seconds=own)
    await lua_env.manager.put_route(route)
    await create_record(lua_env.store, _record(answer="a" * CHUNK_CHARS * 2), route=route)
    channel = _WatchedChannel(lua_env)
    serve_delivery_app(monkeypatch, _FakeApp(channel))

    assert await delivery_module.deliver("m-1")

    assert channel.ledger_kept == pytest.approx(kept, abs=30)
    keyspace = lua_env.store.settings.keyspace
    for key in (
        keyspace.outbound_index_key("twilio", "w-1"),
        keyspace.message_ref_key("twilio", _IDENTITY, _ADDRESS, "w-2"),
    ):
        assert await _kept_seconds(lua_env, key) == pytest.approx(kept, abs=30)


@_BOTH
async def test_a_reply_the_channel_refuses_is_kept_by_its_route_s_retention(lua_env, monkeypatch, own, kept) -> None:
    route = _channel_route(answer_retention_ttl_seconds=own)
    await lua_env.manager.put_route(route)
    await create_record(lua_env.store, _record(), route=route)
    serve_delivery_app(monkeypatch, _FakeApp(ScriptedSendChannel(retryable_fail_on=1)))

    assert await delivery_module.deliver("m-1")

    await _assert_row_kept(lua_env, DeliveryStatus.FAILED, kept)


@_BOTH
async def test_a_polled_answer_is_kept_by_its_route_s_retention(lua_env, own, kept) -> None:
    route = _api_route("chat", answer_retention_ttl_seconds=own)
    await lua_env.manager.put_route(route)
    polled = _record(route_name="chat", door=route.door, thread_id=route_thread_id("chat", "u-1"), client_address="u-1")
    await create_record(lua_env.store, polled, route=route)

    assert await delivery_module.deliver("m-1")

    await _assert_row_kept(lua_env, DeliveryStatus.DELIVERED, kept)


@pytest.mark.parametrize(
    ("installation", "own", "goes_out"),
    [(2, None, False), (2, 3, True), (3, None, True), (3, 2, False)],
)
async def test_an_answer_is_split_into_at_most_its_route_s_own_number_of_messages(
    lua_env, monkeypatch, installation, own, goes_out
) -> None:
    lua_env.store.settings = lua_env.store.settings.model_copy(update={"max_outbound_chunks": installation})
    route = _channel_route(max_outbound_chunks=own)
    await lua_env.manager.put_route(route)
    await create_record(lua_env.store, _record(answer="a" * CHUNK_CHARS * 3), route=route)
    channel = ScriptedSendChannel("w")
    serve_delivery_app(monkeypatch, _FakeApp(channel))

    assert await delivery_module.deliver("m-1")

    record = await lua_env.store.get_record("m-1")
    assert record is not None
    assert record.delivery_status is (DeliveryStatus.PROVISIONAL if goes_out else DeliveryStatus.FAILED)
    assert (channel.sends == ["a" * CHUNK_CHARS] * 3) is goes_out


# -- the keys written beside a record -------------------------------------------------------


@_BOTH
async def test_an_accepted_message_s_ids_are_kept_by_its_route_s_retention(lua_env, own, kept) -> None:
    route = _channel_route(answer_retention_ttl_seconds=own)
    await lua_env.manager.put_route(route)
    await create_record(lua_env.store, _record(inbound_message_id="in-1"), route=route)

    keyspace = lua_env.store.settings.keyspace
    for key in (
        keyspace.newest_inbound_key("twilio", _IDENTITY, _ADDRESS),
        keyspace.message_ref_key("twilio", _IDENTITY, _ADDRESS, "in-1"),
    ):
        assert await _kept_seconds(lua_env, key) == pytest.approx(kept, abs=30)


@_BOTH
async def test_an_ask_and_the_id_of_its_reply_are_kept_by_its_route_s_retention(lua_env, own, kept) -> None:
    route = _channel_route(answer_retention_ttl_seconds=own)
    await lua_env.manager.put_route(route)
    record = _send()
    await lua_env.store.begin_send_record(record, route=route, settle_deadline=time.time() + 60)

    await callback_claim._record_newest_inbound("i-1", "in-2")

    keyspace = lua_env.store.settings.keyspace
    for key in (keyspace.ask_send_key("i-1"), keyspace.newest_inbound_key("twilio", _IDENTITY, _ADDRESS)):
        assert await _kept_seconds(lua_env, key) == pytest.approx(kept, abs=30)


async def test_a_receipt_s_flag_is_kept_by_the_installation_s_retention(lua_env) -> None:
    await lua_env.manager.put_route(_channel_route(answer_retention_ttl_seconds=_OWN))
    await lua_env.store.signal_receipt("twilio", "w-1", DeliveryReceipt.DELIVERED)
    key = lua_env.store.settings.keyspace.receipt_flag_key("twilio", "w-1")
    assert await _kept_seconds(lua_env, key) == pytest.approx(RETENTION, abs=30)


# -- the keys held for a whole thread -------------------------------------------------------


async def _thread_kept(lua_env: LuaEnv, thread_id: str) -> tuple[float, float]:
    keyspace = lua_env.store.settings.keyspace
    return (
        await _kept_seconds(lua_env, keyspace.mode_key(thread_id)),
        await _kept_seconds(lua_env, keyspace.thread_locale_key(thread_id)),
    )


@_BOTH
async def test_a_thread_s_mode_and_language_are_kept_by_its_route_s_retention(lua_env, own, kept) -> None:
    route = _channel_route(answer_retention_ttl_seconds=own)
    await lua_env.manager.put_route(route)
    thread = route_thread_id("line", _ADDRESS)

    await lua_env.manager.modes.set_mode(thread, "manual")
    await lua_env.store.set_thread_locale(thread, "he")
    assert await _thread_kept(lua_env, thread) == pytest.approx((kept, kept), abs=30)

    for key in (
        lua_env.store.settings.keyspace.mode_key(thread),
        lua_env.store.settings.keyspace.thread_locale_key(thread),
    ):
        await lua_env.redis.expire(key, 60)
    await create_record(lua_env.store, _record(), route=route, refresh_mode=True)
    assert await _thread_kept(lua_env, thread) == pytest.approx((kept, kept), abs=30)


async def test_a_hold_on_a_linked_person_outlives_a_quiet_window_of_the_shorter_route(lua_env) -> None:
    """The person's last message came on the route that keeps its answers a shorter time; the other route's records
    of the conversation still stand, and so do the operator's hold and the stated language."""
    long, short = 10 * _OWN, _OWN
    routes = [
        _channel_route("line", _IDENTITY, answer_retention_ttl_seconds=long),
        _channel_route("brief", "+15550003333", answer_retention_ttl_seconds=short),
    ]
    now = datetime.now(UTC)
    addresses = []
    for route in routes:
        await lua_env.manager.put_route(route)
        addresses.append(
            PersonAddress(
                door=route.door,
                routes=[route.route_name],
                our_identity=route.our_identity,
                address=_ADDRESS,
                linked_at=now,
            )
        )
    await lua_env.seed_person(
        Person(person_id="p1", target_kind="agent", target_name="echo", created_at=now, addresses=addresses)
    )
    thread = person_thread_id("p1")
    await lua_env.manager.modes.set_mode(thread, "manual")
    await lua_env.store.set_thread_locale(thread, "he")
    assert await _thread_kept(lua_env, thread) == pytest.approx((long, long), abs=30)

    on_the_shorter = _record(route_name="brief", our_identity="+15550003333", thread_id=thread)
    await create_record(lua_env.store, on_the_shorter, route=routes[1], refresh_mode=True)

    assert await _thread_kept(lua_env, thread) == pytest.approx((long, long), abs=30)
    assert await effective_mode(routes[0], thread) == "manual"


# -- the prune ------------------------------------------------------------------------------


async def _aged(lua_env: LuaEnv, route: ConversationRoute, age: int) -> str:
    """A thread of ``route`` whose one member is ``age`` seconds old and has no row left; its index key."""
    message_id = f"m-{route.route_name}"
    thread = route_thread_id(route.route_name, _ADDRESS)
    record = _record(message_id, route_name=route.route_name, thread_id=thread, created_at=time.time() - age)
    await create_record(lua_env.store, record, route=route)
    keyspace = lua_env.store.settings.keyspace
    await lua_env.redis.delete(keyspace.record_key(message_id))
    return keyspace.thread_index_key(route.route_name, thread)


@pytest.mark.parametrize("passes", ["one", "resumed"])
async def test_the_prune_reads_each_route_s_threads_by_that_route_s_retention(lua_env, monkeypatch, passes) -> None:
    if passes == "resumed":
        # One unit of work a pass: each pass stops after one thread and the next resumes at the next route.
        monkeypatch.setattr("tai42_skeleton.conversations.record_prune._PRUNE_WORK_PER_PASS", 1)
    monkeypatch.setattr(delivery_sweep_module, "_prune_cursor", PRUNE_START)
    routes = {
        "brief": _channel_route("brief", answer_retention_ttl_seconds=_OWN),
        "line": _channel_route("line", answer_retention_ttl_seconds=10 * _OWN),
        "plain": _channel_route("plain"),
    }
    keys = {}
    for name, route in routes.items():
        await lua_env.manager.put_route(route)
        keys[name] = await _aged(lua_env, route, 2 * _OWN)

    for _ in range(1 if passes == "one" else 6):
        await delivery_sweep_module._prune_terminal_indexes()

    held = {name: await lua_env.redis.zcard(key) for name, key in keys.items()}
    assert held == {"brief": 0, "line": 1, "plain": 1}
