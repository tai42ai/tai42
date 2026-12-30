"""Arming and settling a turn's state writes held for its reply's outcome, from the turn's records.

The decision table over the landed record, the arm a record entering ``pending_delivery`` makes,
the failure paths (logged, never raised into the record writer), and the record store's write
paths calling each with the record as the write stored it.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.conversations import DeliveryReceipt

from tai42_skeleton.conversations import outcome_settle as settle_mod
from tai42_skeleton.conversations import record_store_base as base_mod
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.record_scripts import _F_DATA
from tai42_skeleton.conversations.thread_ids import route_thread_id

from .conftest import RETENTION, LuaEnv, create_record, sent

_ADDRESS = "+15550002222"
_TOKEN = "worker-1"


def _channel(message_id: str = "m-1", **update: Any) -> ConversationRecord:
    now = time.time()
    fields: dict[str, Any] = {
        "message_id": message_id,
        "route_name": "line",
        "door": "channel:twilio",
        "thread_id": route_thread_id("line", _ADDRESS),
        "client_address": _ADDRESS,
        "our_identity": "+15550001111",
        "origin": "client",
        "inbound_text": "hi",
        "answer_status": "answered",
        "answer": "hello",
        "created_at": now,
        "updated_at": now,
    }
    fields.update(update)
    return ConversationRecord(**fields)


def _api(message_id: str = "m-1", **update: Any) -> ConversationRecord:
    now = time.time()
    fields: dict[str, Any] = {
        "message_id": message_id,
        "route_name": "chat",
        "door": "api:conversations-messages",
        "thread_id": "bridge:chat:alice/user-7",
        "client_address": "alice/user-7",
        "caller_principal": "alice",
        "origin": "client",
        "inbound_text": "hi",
        "answer_status": "answered",
        "answer": "hello",
        "created_at": now,
        "updated_at": now,
    }
    fields.update(update)
    return ConversationRecord(**fields)


def _silent(**update: Any) -> ConversationRecord:
    return _channel(delivery_status=DeliveryStatus.SILENT, answer_status=None, answer=None, **update)


def _session_took(status: DeliveryStatus, **update: Any) -> ConversationRecord:
    """The record of a message a session took, the session's turn on it over; a greeting where it says one."""
    greeting = {} if status is not DeliveryStatus.SILENT else {"answer_status": None, "answer": None}
    return _channel(delivery_status=status, target_kind="session", target_name="s-1", **greeting, **update)


def _completion(**update: Any) -> ConversationRecord:
    """A park completion's record: the operator origin bound to the turn that parked."""
    return _channel(
        message_id="c-1",
        origin="operator",
        inbound_text="",
        caller_principal="completion",
        turn_message_id="m-1",
        **update,
    )


def _first_landing(record: ConversationRecord) -> ConversationRecord:
    """``record`` as the landing that first put it in an announced status stores it."""
    return record.model_copy(update={"first_announced_status": record.delivery_status})


class _Verbs:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.raises: BaseException | None = None

    async def release(self, turn_id: str, status: str) -> None:
        self.calls.append(("release", turn_id, status))
        if self.raises is not None:
            raise self.raises

    async def unmade(self, turn_id: str) -> int:
        self.calls.append(("unmade", turn_id))
        if self.raises is not None:
            raise self.raises
        return 1

    async def park(self, turn_id: str | None) -> int:
        self.calls.append(("park", str(turn_id)))
        if self.raises is not None:
            raise self.raises
        return 1

    async def rearm(self, turn_id: str) -> int:
        self.calls.append(("rearm", turn_id))
        if self.raises is not None:
            raise self.raises
        return 1


@pytest.fixture
def verbs(monkeypatch: pytest.MonkeyPatch) -> _Verbs:
    recorded = _Verbs()
    monkeypatch.setattr(settle_mod, "release_outcome_writes", recorded.release)
    monkeypatch.setattr(settle_mod, "finish_outcome_writes_unmade", recorded.unmade)
    monkeypatch.setattr(settle_mod, "park_outcome_writes", recorded.park)
    monkeypatch.setattr(settle_mod, "rearm_outcome_writes", recorded.rearm)
    return recorded


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (_first_landing(_channel(delivery_status=DeliveryStatus.PROVISIONAL)), [("release", "m-1", "provisional")]),
        (_first_landing(_channel(delivery_status=DeliveryStatus.DELIVERED)), [("release", "m-1", "delivered")]),
        (_first_landing(_channel(delivery_status=DeliveryStatus.FAILED)), [("release", "m-1", "failed")]),
        (
            _channel(delivery_status=DeliveryStatus.DELIVERED, first_announced_status=DeliveryStatus.PROVISIONAL),
            [("release", "m-1", "provisional")],
        ),
        (_first_landing(_silent()), [("release", "m-1", "silent")]),
        (
            _first_landing(_api(delivery_status=DeliveryStatus.DELIVERED, answer_status="silent", answer=None)),
            [("release", "m-1", "delivered")],
        ),
        (_first_landing(_completion(delivery_status=DeliveryStatus.DELIVERED)), [("release", "m-1", "delivered")]),
        (
            _first_landing(_completion(delivery_status=DeliveryStatus.SILENT, answer_status=None, answer=None)),
            [("release", "m-1", "silent")],
        ),
        (
            _channel(
                delivery_status=DeliveryStatus.DELIVERED,
                answer_status="error",
                answer="Sorry, that failed.",
                error="boom",
            ),
            [("unmade", "m-1")],
        ),
        (
            _completion(
                delivery_status=DeliveryStatus.DELIVERED,
                answer_status="error",
                answer="Sorry, that failed.",
                error="boom",
            ),
            [("unmade", "m-1")],
        ),
        (
            _channel(delivery_status=DeliveryStatus.MERGED, answer_status=None, answer=None, successor_id="m-2"),
            [("unmade", "m-1")],
        ),
        (
            _api(delivery_status=DeliveryStatus.DELIVERED, answer_status="superseded", answer=None, successor_id="m-2"),
            [("unmade", "m-1")],
        ),
        (_silent(reply_pending=True), [("park", "m-1")]),
        (_first_landing(_session_took(DeliveryStatus.SILENT)), [("park", "m-1")]),
        (_first_landing(_session_took(DeliveryStatus.DELIVERED)), [("park", "m-1")]),
        (
            _first_landing(_session_took(DeliveryStatus.DELIVERED, answer_status="error", error="boom")),
            [("unmade", "m-1")],
        ),
        (_channel(delivery_status=DeliveryStatus.SHED, answer_status=None, answer=None), []),
        (
            _channel(
                delivery_status=DeliveryStatus.DELIVERED,
                origin="operator",
                inbound_text="",
                caller_principal="ops-key",
                operator_send=True,
            ),
            [],
        ),
    ],
    ids=[
        "provisional-releases",
        "delivered-releases",
        "medium-refused-releases",
        "a-later-landing-releases-with-the-first-announced-status",
        "channel-silent-releases",
        "api-silent-releases",
        "completion-releases-on-the-parked-turn",
        "silent-completion-releases",
        "error-finishes-unmade",
        "error-completion-finishes-unmade",
        "merged-finishes-unmade",
        "superseded-finishes-unmade",
        "reply-pending-parks",
        "a-session-s-message-landing-after-its-turn-parks",
        "a-session-s-message-s-greeting-landing-after-its-turn-parks",
        "a-session-s-refused-message-finishes-unmade",
        "shed-settles-nothing",
        "no-turn-settles-nothing",
    ],
)
async def test_the_landed_record_decides_the_turns_held_writes(
    verbs: _Verbs, record: ConversationRecord, expected: list[tuple[str, ...]]
) -> None:
    await settle_mod.settle_outcome_writes(record)
    assert verbs.calls == expected


async def test_a_send_record_settles_nothing(verbs: _Verbs) -> None:
    send = _channel(
        message_id="s-1",
        origin="send",
        inbound_text="",
        delivery_status=DeliveryStatus.DELIVERED,
        turn_message_id="m-1",
        sent_by="notify",
    )
    await settle_mod.settle_outcome_writes(send)
    assert verbs.calls == []


async def test_a_failed_settle_is_logged_at_error_and_never_raised(
    verbs: _Verbs, caplog: pytest.LogCaptureFixture
) -> None:
    verbs.raises = ConnectionError("states store down")
    with caplog.at_level(logging.ERROR, logger=settle_mod.__name__):
        await settle_mod.settle_outcome_writes(
            _channel(delivery_status=DeliveryStatus.DELIVERED, first_announced_status=DeliveryStatus.PROVISIONAL)
        )
    assert verbs.calls == [("release", "m-1", "provisional")]
    [entry] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "turn m-1" in entry.getMessage()
    assert "landing in 'delivered' (first announced 'provisional')" in entry.getMessage()
    assert entry.exc_info is not None


async def test_a_landed_record_without_its_first_announced_status_is_logged_never_released(
    verbs: _Verbs, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger=settle_mod.__name__):
        await settle_mod.settle_outcome_writes(_channel(delivery_status=DeliveryStatus.DELIVERED))
    assert verbs.calls == []
    [entry] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert entry.exc_info is not None
    assert "without its first announced status" in str(entry.exc_info[1])


async def test_a_failed_park_is_logged_at_error_and_never_raised(
    verbs: _Verbs, caplog: pytest.LogCaptureFixture
) -> None:
    verbs.raises = ConnectionError("states store down")
    with caplog.at_level(logging.ERROR, logger=settle_mod.__name__):
        await settle_mod.settle_outcome_writes(_silent(reply_pending=True))
    assert verbs.calls == [("park", "m-1")]
    [entry] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "turn m-1" in entry.getMessage()
    assert entry.exc_info is not None


# -- the arm before the send -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (_channel(delivery_status=DeliveryStatus.PENDING_DELIVERY), [("rearm", "m-1")]),
        (_completion(delivery_status=DeliveryStatus.PENDING_DELIVERY), [("rearm", "m-1")]),
        (_silent(reply_pending=True), []),
        (_session_took(DeliveryStatus.PENDING_DELIVERY), []),
        (
            _channel(
                message_id="s-1",
                origin="send",
                inbound_text="",
                delivery_status=DeliveryStatus.PENDING_DELIVERY,
                turn_message_id="m-1",
                sent_by="notify",
            ),
            [],
        ),
        (
            _channel(
                delivery_status=DeliveryStatus.PENDING_DELIVERY,
                origin="operator",
                inbound_text="",
                caller_principal="ops-key",
                operator_send=True,
            ),
            [],
        ),
    ],
    ids=[
        "reply-arms",
        "completion-arms-the-parked-turn",
        "reply-pending-arms-nothing",
        "a-session-s-message-s-greeting-arms-nothing",
        "send-arms-nothing",
        "no-turn",
    ],
)
async def test_the_completed_record_decides_what_is_armed(
    verbs: _Verbs, record: ConversationRecord, expected: list[tuple[str, ...]]
) -> None:
    await settle_mod.arm_outcome_writes(record)
    assert verbs.calls == expected


async def test_a_failed_arm_is_logged_at_error_and_never_raised(
    verbs: _Verbs, caplog: pytest.LogCaptureFixture
) -> None:
    verbs.raises = ConnectionError("states store down")
    with caplog.at_level(logging.ERROR, logger=settle_mod.__name__):
        await settle_mod.arm_outcome_writes(_channel(delivery_status=DeliveryStatus.PENDING_DELIVERY))
    assert verbs.calls == [("rearm", "m-1")]
    [entry] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "turn m-1" in entry.getMessage()
    assert entry.exc_info is not None


# -- the record store's write paths ----------------------------------------------------------------


@pytest.fixture
def armed(monkeypatch: pytest.MonkeyPatch) -> list[ConversationRecord]:
    seen: list[ConversationRecord] = []

    async def _arm(record: ConversationRecord) -> None:
        seen.append(record)

    monkeypatch.setattr(base_mod, "arm_outcome_writes", _arm)
    return seen


async def test_a_turn_completing_arms_before_its_reply_is_sent(
    lua_env: LuaEnv, armed: list[ConversationRecord]
) -> None:
    await create_record(
        lua_env.store,
        _channel(delivery_status=DeliveryStatus.ACCEPTED, answer_status=None, answer=None),
        intake_token=_TOKEN,
    )
    assert armed == []
    assert await lua_env.store.complete_turn(_channel(delivery_status=DeliveryStatus.PENDING_DELIVERY)) == 1
    assert [(r.message_id, r.delivery_status) for r in armed] == [("m-1", DeliveryStatus.PENDING_DELIVERY)]


async def test_a_turn_completing_too_late_arms_nothing(lua_env: LuaEnv, armed: list[ConversationRecord]) -> None:
    await create_record(lua_env.store, _channel(delivery_status=DeliveryStatus.PENDING_DELIVERY))
    armed.clear()
    assert await lua_env.store.complete_turn(_channel(delivery_status=DeliveryStatus.PENDING_DELIVERY)) == 0
    assert armed == []


async def test_a_record_created_pending_delivery_arms(lua_env: LuaEnv, armed: list[ConversationRecord]) -> None:
    await create_record(lua_env.store, _completion(delivery_status=DeliveryStatus.PENDING_DELIVERY))
    assert [(r.message_id, r.delivery_status) for r in armed] == [("c-1", DeliveryStatus.PENDING_DELIVERY)]


async def test_a_record_created_at_intake_arms_nothing(lua_env: LuaEnv, armed: list[ConversationRecord]) -> None:
    await create_record(
        lua_env.store,
        _channel(delivery_status=DeliveryStatus.ACCEPTED, answer_status=None, answer=None),
        intake_token=_TOKEN,
    )
    assert armed == []


# -- the landing chokepoint ------------------------------------------------------------------------


@pytest.fixture
def settled(monkeypatch: pytest.MonkeyPatch) -> list[ConversationRecord]:
    seen: list[ConversationRecord] = []

    async def _settle(record: ConversationRecord) -> None:
        seen.append(record)

    monkeypatch.setattr(base_mod, "settle_outcome_writes", _settle)
    return seen


async def test_a_landing_settles_with_the_record_as_the_write_stored_it(
    lua_env: LuaEnv, settled: list[ConversationRecord]
) -> None:
    record = _channel(delivery_status=DeliveryStatus.PENDING_DELIVERY)
    await create_record(lua_env.store, record)
    assert await lua_env.store.claim_delivery("m-1", time.time(), _TOKEN, 60) == 1
    assert settled == []
    assert (
        await lua_env.store.mark_provisional(
            "m-1", sent("w-1"), 1, time.time(), _TOKEN, retention_ttl_seconds=RETENTION
        )
        == 1
    )
    assert [(r.message_id, r.delivery_status) for r in settled] == [("m-1", DeliveryStatus.PROVISIONAL)]


async def test_a_receipt_landing_after_provisional_carries_provisional_as_the_first_announced_status(
    lua_env: LuaEnv, settled: list[ConversationRecord]
) -> None:
    await create_record(lua_env.store, _channel(delivery_status=DeliveryStatus.PENDING_DELIVERY))
    assert await lua_env.store.claim_delivery("m-1", time.time(), _TOKEN, 60) == 1
    assert (
        await lua_env.store.mark_provisional(
            "m-1", sent("w-1"), 1, time.time(), _TOKEN, retention_ttl_seconds=RETENTION
        )
        == 1
    )
    assert await lua_env.store.ingest_receipt("m-1", "w-1", DeliveryReceipt.DELIVERED, time.time()) == 1

    assert [(r.delivery_status, r.first_announced_status) for r in settled] == [
        (DeliveryStatus.PROVISIONAL, DeliveryStatus.PROVISIONAL),
        (DeliveryStatus.DELIVERED, DeliveryStatus.PROVISIONAL),
    ]


async def test_the_status_a_receipt_taken_during_the_send_settles_is_the_first_announced(
    lua_env: LuaEnv, settled: list[ConversationRecord]
) -> None:
    await create_record(lua_env.store, _channel(delivery_status=DeliveryStatus.PENDING_DELIVERY))
    assert await lua_env.store.claim_delivery("m-1", time.time(), _TOKEN, 60) == 1
    assert await lua_env.store.ingest_receipt("m-1", "w-1", DeliveryReceipt.DELIVERED, time.time()) == 2
    assert (
        await lua_env.store.mark_provisional(
            "m-1", sent("w-1"), 1, time.time(), _TOKEN, retention_ttl_seconds=RETENTION
        )
        == 2
    )

    assert [(r.delivery_status, r.first_announced_status) for r in settled] == [
        (DeliveryStatus.DELIVERED, DeliveryStatus.DELIVERED)
    ]


async def test_a_silent_landing_carries_its_reply_pending_mark(
    lua_env: LuaEnv, settled: list[ConversationRecord]
) -> None:
    await create_record(
        lua_env.store,
        _channel(delivery_status=DeliveryStatus.ACCEPTED, answer_status=None, answer=None),
        intake_token=_TOKEN,
    )
    assert await lua_env.store.complete_silent(_silent(reply_pending=True)) == 1
    [landed] = settled
    assert landed.delivery_status is DeliveryStatus.SILENT
    assert landed.reply_pending is True


async def test_an_unreadable_landing_settles_nothing_and_says_so(
    lua_env: LuaEnv, settled: list[ConversationRecord], caplog: pytest.LogCaptureFixture
) -> None:
    await create_record(lua_env.store, _channel())
    await lua_env.redis.hset(lua_env.store.settings.keyspace.record_key("m-1"), _F_DATA, "{not json")
    with caplog.at_level(logging.WARNING, logger=base_mod.__name__):
        assert await lua_env.store.mark_unreadable("m-1", time.time()) == 1
    assert settled == []
    assert "settles no held state writes" in caplog.text


# -- a turn whose writes were held after its replies went out ----------------------------------------------------


def _session_reply(
    message_id: str, status: DeliveryStatus, first_announced: DeliveryStatus | None = None
) -> ConversationRecord:
    return _completion().model_copy(
        update={"message_id": message_id, "delivery_status": status, "first_announced_status": first_announced}
    )


def _read(*replies: ConversationRecord) -> Callable[[], Awaitable[list[ConversationRecord]]]:
    async def read() -> list[ConversationRecord]:
        return list(replies)

    return read


async def test_a_replied_turn_releases_on_its_oldest_landed_reply(verbs: _Verbs) -> None:
    replies = [
        _session_reply("r-1", DeliveryStatus.PENDING_DELIVERY),
        _session_reply("r-2", DeliveryStatus.DELIVERED, DeliveryStatus.DELIVERED),
        _session_reply("r-3", DeliveryStatus.FAILED, DeliveryStatus.FAILED),
    ]

    await settle_mod.settle_replied_turn_writes("m-1", _read(*replies))

    assert verbs.calls == [("release", "m-1", "delivered")]


async def test_a_replied_turn_releases_with_its_reply_s_first_announced_status(verbs: _Verbs) -> None:
    reply = _session_reply("r-1", DeliveryStatus.DELIVERED, DeliveryStatus.PROVISIONAL)

    await settle_mod.settle_replied_turn_writes("m-1", _read(reply))

    assert verbs.calls == [("release", "m-1", "provisional")]


async def test_a_replied_turn_none_of_whose_replies_landed_is_left_to_the_first_landing(verbs: _Verbs) -> None:
    await settle_mod.settle_replied_turn_writes("m-1", _read(_session_reply("r-1", DeliveryStatus.PENDING_DELIVERY)))

    assert verbs.calls == []


async def test_a_turn_that_sent_no_reply_finishes_its_writes_unmade(verbs: _Verbs) -> None:
    await settle_mod.settle_replied_turn_writes("m-1", _read())

    assert verbs.calls == [("unmade", "m-1")]


async def test_a_replied_turn_s_failed_settle_is_logged_never_raised(
    verbs: _Verbs, caplog: pytest.LogCaptureFixture
) -> None:
    verbs.raises = ConnectionError("states store down")

    with caplog.at_level(logging.ERROR):
        await settle_mod.settle_replied_turn_writes(
            "m-1", _read(_session_reply("r-1", DeliveryStatus.DELIVERED, DeliveryStatus.DELIVERED))
        )

    assert "were not settled" in caplog.text
