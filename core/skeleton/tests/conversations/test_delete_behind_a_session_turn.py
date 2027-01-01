"""A thread delete and a person erase that meet a session's turn holding the thread's order while an ask waits.

The message is accepted at the real door and its turn scheduled for real, so the thread's order is held to the end of
the session's turn; the delete and the erase are the real operations. The sessions are faked at the hand-over and at
the close: a forced close ends the turn.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

import pytest
from tai42_contract.conversations import ConversationEvent, ConversationEventSubmission, TargetConversationConfig
from tai42_contract.sessions import SessionRecord
from tai42_kit.time_testing import in_virtual_time, park_until, poll_until

from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import session_replies as session_replies_module
from tai42_skeleton.conversations.caps import ThreadBusyError, get_turn_caps
from tai42_skeleton.conversations.ledger import ChannelSendLedger
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.thread_ids import thread_address
from tai42_skeleton.conversations.turn import event_door as event_door_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.conversations import thread_sessions as thread_sessions_module
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim
from tai42_skeleton.sessions.address_reply import SessionReply

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.conversation_delivery import serve_delivery_app
from .conftest import (
    FakeChannel,
    _connected,
    _fake_bind,
    _FakeApp,
    _settle,
    admit_every_use,
    hold_thread_turn,
    record_is,
)
from .delivery_harness import drain_spawned_deliveries, no_grace_timers
from .linked_erase import (
    LINE,
    LINE_B,
    LINE_IDENTITY,
    P1,
    P2,
    Q1,
    Q2,
    P,
    Q,
    channel_address,
    person,
    person_thread_id,
    route_thread_id,
    standing_records,
    states_pg,
    world,
)
from .session_delivery import FakeSessions, serve_sessions

pytestmark = pytest.mark.usefixtures("door_context", world.__name__, states_pg.__name__)

_STRANGER = "+15550007777"
_THREAD = route_thread_id(LINE.route_name, _STRANGER)


class _Sessions(FakeSessions):
    """One session per record key, each input's turn waiting until a forced close ends it; the closes are recorded.

    The map's open passes over an ended session, as the real one does.
    """

    def __init__(self) -> None:
        super().__init__()
        self.entries: dict[tuple[str, str], str] = {}
        self.states: dict[str, str] = {}
        self.closed: list[tuple[str, bool]] = []
        self.state_after_close = "closed"
        self.line_sent: list[str] = []
        self._ended: dict[str, asyncio.Event] = {}

    def entry(self, route_name: str, key: str) -> str:
        """The session the key of ``route_name`` goes to, opened idle where it had none."""
        if (route_name, key) not in self.entries:
            self._open((route_name, key))
        return self.entries[route_name, key]

    def _open(self, origin: tuple[str, str]) -> None:
        """Point the key's entry at a new session, idle and opened for it."""
        session_id = f"s-{len(self.states) + 1}"
        self.entries[origin] = session_id
        self.states[session_id] = "idle"

    async def record_key_session_opened(self, agent: str, claim: RecordKeyClaim) -> str:
        if self.states[self.entry(claim.name, claim.key)] in {"closing", "closed"}:
            self._open((claim.name, claim.key))
        return self.entry(claim.name, claim.key)

    async def deliver_input(self, session_id: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.states[session_id] = "waiting"
        self._ended[session_id] = asyncio.Event()
        taken = await super().deliver_input(session_id, *args, **kwargs)
        return {**taken, "input_id": f"in-{len(self.inputs)}"}

    async def until_input_ended(self, session_id: str, input_id: str) -> None:
        await park_until(self._ended.setdefault(session_id, asyncio.Event()))

    def end_turns(self) -> None:
        for session_id in self.states:
            self.end(session_id)

    def end(self, session_id: str) -> None:
        self._ended.setdefault(session_id, asyncio.Event()).set()

    async def map_entry(self, kind: str, name: str, key: str) -> str | None:
        return self.entries.get((name, key))

    async def reached_session(self, session_id: str) -> SessionRecord:
        return SessionRecord.model_construct(id=session_id, state=self.states[session_id], open_work={})

    async def close_reached(self, record: SessionRecord, force: bool) -> dict[str, Any]:
        self.closed.append((record.id, force))
        self.states[record.id] = self.state_after_close
        self.end(record.id)
        return {}


@pytest.fixture
def sessions(world, monkeypatch) -> _Sessions:
    fake = _Sessions()
    serve_sessions(monkeypatch, fake)
    monkeypatch.setattr(route_identity_module, "bind_execution_identity", _fake_bind)
    monkeypatch.setattr(route_identity_module, "check_act", admit_every_use)
    for name in ("map_entry", "reached_session", "close_reached"):
        monkeypatch.setattr(thread_sessions_module, name, getattr(fake, name))

    async def line_delivered(reply_id: str) -> bool:
        fake.line_sent.append(reply_id)
        return True

    monkeypatch.setattr(session_replies_module, "deliver", line_delivered)
    return fake


async def _accepted(address: str, text: str, provider_id: str) -> str:
    """A message of ``address`` accepted on ``line``; its id."""
    return await intake_module.accept(
        "twilio",
        LINE_IDENTITY,
        address,
        address,
        text,
        provider_id,
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )


async def _waiting_message(address: str) -> str:
    """A message of ``address`` on ``line`` that its session took, the turn on it waiting; its id."""
    message_id = await _accepted(address, "hi", f"PID-{address}")
    await poll_until(lambda: record_is(message_id, DeliveryStatus.SILENT))
    return message_id


async def _threads_in_the_route_index(world) -> list[str]:
    """The threads the stored index of the route ``line`` holds."""
    return await world.redis.zrange(world.settings.keyspace.route_threads_key(LINE.route_name), 0, -1)


def _now() -> float:
    return asyncio.get_running_loop().time()


@in_virtual_time
async def test_an_unforced_delete_of_a_waiting_turn_s_thread_is_the_close_s_409_at_once(world, sessions):
    await world.routes(LINE)
    message_id = await _waiting_message(_STRANGER)
    began = _now()

    with pytest.raises(ConflictError, match="a turn is running; close with force to stop it") as refused:
        await ops.delete_conversation_thread(LINE.route_name, _THREAD)

    assert refused.value.extra == {"code": "close_refused"}
    assert _now() - began < 1
    assert sessions.closed == []
    assert await standing_records(world, [message_id]) == [message_id]
    sessions.end_turns()
    await _settle()


@in_virtual_time
async def test_a_forced_delete_of_a_waiting_turn_s_thread_closes_the_session_and_forgets_the_thread_at_once(
    world, sessions
):
    await world.routes(LINE)
    message_id = await _waiting_message(_STRANGER)
    began = _now()

    result = await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)

    assert _now() - began < 1
    assert result["removed"] == 1
    assert {session_id for session_id, _force in sessions.closed} == {"s-1"}
    assert all(force for _session_id, force in sessions.closed)
    assert await standing_records(world, [message_id]) == []
    await _settle()


@in_virtual_time
async def test_a_linked_person_s_delete_with_one_route_s_turn_waiting_closes_no_session(world, sessions):
    await world.routes(LINE, LINE_B)
    await world.seed(person(P, channel_address(LINE, P1), channel_address(LINE_B, P2)), state=False)
    sessions.entry(LINE_B.route_name, f"@person:{P}")
    await _waiting_message(P1)
    assert sorted(sessions.states.values()) == ["idle", "waiting"]
    began = _now()

    with pytest.raises(ConflictError, match="a turn is running; close with force to stop it"):
        await ops.delete_conversation_thread(LINE_B.route_name, person_thread_id(P))

    assert _now() - began < 1
    assert sessions.closed == []
    sessions.end_turns()
    await _settle()


@pytest.mark.parametrize("ended", ["closing", "closed"])
@in_virtual_time
async def test_a_forced_delete_whose_order_another_takes_is_the_503_and_a_retry_finishes_it(world, sessions, ended):
    sessions.state_after_close = ended
    await world.routes(LINE)
    message_id = await _waiting_message(_STRANGER)
    holding, release = asyncio.Event(), asyncio.Event()
    holder = asyncio.create_task(hold_thread_turn(get_turn_caps(), _THREAD, holding, release))
    await asyncio.sleep(0.1)

    with pytest.raises(ThreadBusyError):
        await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)

    assert holding.is_set()
    assert sessions.closed == [("s-1", True)]
    assert await standing_records(world, [message_id]) == [message_id]
    release.set()
    await holder

    result = await ops.delete_conversation_thread(LINE.route_name, _THREAD)

    assert result["removed"] == 1
    assert await standing_records(world, [message_id]) == []
    await _settle()


async def _transcript(thread_id: str) -> list[dict[str, Any]]:
    """The records of ``thread_id`` on ``line`` as the transcript door reads them for the route's owner."""
    with bound_caller_identity(LINE.owner):
        return (await ops.get_conversation_thread(LINE.route_name, thread_id))["items"]


async def _threads_the_owner_lists() -> list[tuple[str, int]]:
    """Each thread of ``line`` as the listing door reads it for the route's owner, with its record count."""
    with bound_caller_identity(LINE.owner):
        items = (await ops.list_conversation_threads(LINE.route_name))["items"]
    return [(item["thread_id"], item["message_count"]) for item in items]


def _handed(sessions: _Sessions, message_id: str) -> dict[str, Any]:
    """The ``reply_to`` the input of ``message_id`` was handed to its session with."""
    (reply_to,) = [
        reply_to for _s, _b, reply_to, _d in sessions.inputs if reply_to and reply_to["message_id"] == message_id
    ]
    return reply_to


def _late_reply(
    reply_to: dict[str, Any], text: str | None, line: Literal["unavailable", "error"] = "error"
) -> SessionReply:
    """What ``s-1`` sends late to the input ``reply_to`` names: its ``line``, or a final of ``text``."""
    if text is None:
        reply_id, sent_line, session_id = f"session-s-1-input-{reply_to['message_id']}", line, None
    else:
        reply_id, sent_line, session_id = "session-s-1-3", None, "s-1"
    return SessionReply(
        reply_id=reply_id,
        route_name=reply_to["route"],
        address=reply_to["address"],
        text=text,
        inbound_kind=reply_to["inbound_kind"],
        line=sent_line,
        turn_message_id=reply_to["message_id"],
        session_id=session_id,
    )


@pytest.mark.parametrize("text", [None, "half an answer"])
@in_virtual_time
async def test_a_stopped_turn_s_late_line_or_final_sent_after_the_forced_delete_is_a_record_of_its_address_s_thread(
    world, sessions, text
):
    await world.routes(LINE)
    message_id = await _waiting_message(_STRANGER)
    result = await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)
    assert result["removed"] == 1
    assert await _threads_in_the_route_index(world) == []
    reply_to = _handed(sessions, message_id)
    assert reply_to["inbound_kind"] == "message"

    reply = _late_reply(reply_to, text)
    await session_replies_module.send_session_reply(reply)

    assert sessions.line_sent == [reply.reply_id]
    assert await standing_records(world, [message_id, reply.reply_id]) == [reply.reply_id]
    assert await _threads_in_the_route_index(world) == [_THREAD]
    assert await _threads_the_owner_lists() == [(_THREAD, 1)]
    (late,) = await _transcript(_THREAD)
    assert (late["message_id"], late["turn_message_id"]) == (reply.reply_id, None if text is None else message_id)
    assert sessions.entries == {(LINE.route_name, _STRANGER): "s-1"}
    again = await ops.delete_conversation_thread(LINE.route_name, _THREAD)
    assert again["removed"] == 1
    assert await _threads_in_the_route_index(world) == []
    await _settle()


@pytest.mark.parametrize("text", [None, "half an answer"])
@in_virtual_time
async def test_a_stopped_turn_s_late_line_or_final_minted_before_the_teardown_is_minted_again_and_sent_once(
    world, sessions, monkeypatch, text
):
    await world.routes(LINE)
    message_id = await _waiting_message(_STRANGER)
    reply = _late_reply(_handed(sessions, message_id), text)
    calls = 0

    async def torn_down_before_the_first_send(reply_id: str) -> bool:
        nonlocal calls
        calls += 1
        if calls > 1:
            sessions.line_sent.append(reply_id)
            return True
        minted = await world.lua_env.store.get_record(reply_id)
        assert minted is not None
        assert minted.thread_id == _THREAD
        result = await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)
        assert result["removed"] == 2
        return await delivery_module.deliver(reply_id)

    monkeypatch.setattr(session_replies_module, "deliver", torn_down_before_the_first_send)
    await session_replies_module.send_session_reply(reply)

    assert sessions.line_sent == [reply.reply_id]
    assert await standing_records(world, [message_id, reply.reply_id]) == [reply.reply_id]
    assert await _threads_the_owner_lists() == [(_THREAD, 1)]
    (late,) = await _transcript(_THREAD)
    assert (late["message_id"], late["turn_message_id"]) == (reply.reply_id, None if text is None else message_id)
    assert sessions.entries == {(LINE.route_name, _STRANGER): "s-1"}
    await _settle()


def _forget_thread_before(monkeypatch, owner: type, step: str, call: int) -> list[int]:
    """Force-delete ``_THREAD`` once, right before ``owner``'s ``step`` runs for the ``call``-th time.

    Returns how many records the delete removed, filled as it runs.
    """
    real = getattr(owner, step)
    removed: list[int] = []
    calls = 0

    async def forgotten_first(self, *args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == call:
            result = await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)
            removed.append(result["removed"])
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(owner, step, forgotten_first)
    return removed


def _deliver_for_real(monkeypatch, channel: FakeChannel) -> list[bool]:
    """Drive the replies through the real delivery on ``channel``; returns what each delivery answered."""
    returned: list[bool] = []

    async def delivered(reply_id: str) -> bool:
        returned.append(await delivery_module.deliver(reply_id))
        return returned[-1]

    serve_delivery_app(monkeypatch, _FakeApp(channel))
    monkeypatch.setattr(session_replies_module, "deliver", delivered)
    return returned


@pytest.mark.parametrize("text", [None, "half an answer"])
@pytest.mark.parametrize(
    ("owner", "step", "call"),
    [
        pytest.param(ConversationRecordStore, "claim_delivery", 1, id="delivery-claim"),
        pytest.param(ConversationRecordStore, "bump_attempt", 1, id="attempt"),
        pytest.param(ChannelSendLedger, "sent_chunks", 1, id="ledger"),
        pytest.param(ConversationRecordStore, "claim_delivery", 2, id="chunk-claim"),
    ],
)
@pytest.mark.usefixtures(no_grace_timers.__name__)
@in_virtual_time
async def test_a_reply_forgotten_on_the_way_to_its_first_chunk_is_minted_again_and_sent_once(
    world, sessions, monkeypatch, caplog, owner, step, call, text
):
    await world.routes(LINE)
    message_id = await _waiting_message(_STRANGER)
    reply = _late_reply(_handed(sessions, message_id), text)
    channel = FakeChannel()
    returned = _deliver_for_real(monkeypatch, channel)
    removed = _forget_thread_before(monkeypatch, owner, step, call)

    await session_replies_module.send_session_reply(reply)

    assert removed == [2]
    assert returned == [False, True]
    assert len(channel.sends) == 1
    record = await world.lua_env.store.get_record(reply.reply_id)
    assert record is not None
    assert (record.delivery_status, record.attempts) == (DeliveryStatus.PROVISIONAL, 1)
    assert await _threads_the_owner_lists() == [(_THREAD, 1)]
    assert not any("lost the delivery lease" in message for message in caplog.messages)
    await _settle()


def _forget_thread_behind_the_holder_s_claim(monkeypatch) -> list[int]:
    """Force-delete ``_THREAD`` once, right after the running task's first delivery claim is answered.

    Any other task's claim is answered first and its drive held until the delete landed. Returns how many
    records the delete removed, filled as it runs.
    """
    real = ConversationRecordStore.claim_delivery
    holder = asyncio.current_task()
    deleted = asyncio.Event()
    removed: list[int] = []

    async def claimed(self, *args: Any, **kwargs: Any) -> int:
        answer = await real(self, *args, **kwargs)
        if asyncio.current_task() is not holder:
            await park_until(deleted)
        elif not deleted.is_set():
            result = await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)
            removed.append(result["removed"])
            deleted.set()
        return answer

    monkeypatch.setattr(ConversationRecordStore, "claim_delivery", claimed)
    return removed


@pytest.mark.parametrize("text", [None, "half an answer"])
@pytest.mark.parametrize("recovery", [delivery_module.sweep_stalled_deliveries, delivery_module.redrive_pending])
@pytest.mark.usefixtures(no_grace_timers.__name__)
@in_virtual_time
async def test_a_reply_a_recovery_pass_meets_before_its_holder_claims_it_is_the_holder_s_to_mint_again(
    world, sessions, monkeypatch, recovery, text
):
    await world.routes(LINE)
    message_id = await _waiting_message(_STRANGER)
    reply = _late_reply(_handed(sessions, message_id), text)
    channel = FakeChannel()
    _deliver_for_real(monkeypatch, channel)
    deliver = session_replies_module.deliver
    recovered = False

    async def behind_the_recovery_pass(reply_id: str) -> bool:
        nonlocal recovered
        if not recovered:
            recovered = True
            await recovery()
            await asyncio.sleep(0.1)
        return await deliver(reply_id)

    monkeypatch.setattr(session_replies_module, "deliver", behind_the_recovery_pass)
    removed = _forget_thread_behind_the_holder_s_claim(monkeypatch)

    await session_replies_module.send_session_reply(reply)
    await drain_spawned_deliveries()

    assert removed == [2]
    assert len(channel.sends) == 1
    assert await standing_records(world, [message_id, reply.reply_id]) == [reply.reply_id]
    assert await _threads_the_owner_lists() == [(_THREAD, 1)]
    await _settle()


class _ForgettingChannel(FakeChannel):
    """Force-deletes ``_THREAD`` while it takes a chunk."""

    async def notify(self, notification):
        await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)
        return await super().notify(notification)


@pytest.mark.usefixtures(no_grace_timers.__name__)
@in_virtual_time
async def test_a_reply_forgotten_after_its_first_chunk_was_accepted_is_not_sent_again(
    world, sessions, monkeypatch, caplog
):
    await world.routes(LINE)
    message_id = await _waiting_message(_STRANGER)
    reply = _late_reply(_handed(sessions, message_id), "half an answer " * 200)
    channel = _ForgettingChannel()
    returned = _deliver_for_real(monkeypatch, channel)

    await session_replies_module.send_session_reply(reply)

    assert returned == [True]
    assert len(channel.sends) == 1
    assert await standing_records(world, [message_id, reply.reply_id]) == []
    assert not any("lost the delivery lease" in message for message in caplog.messages)
    assert any(reply.reply_id in message and "after 1/2 chunk(s)" in message for message in caplog.messages)
    await _settle()


@in_virtual_time
async def test_an_attempt_counted_on_a_record_that_is_gone_makes_no_row(world):
    store = world.lua_env.store

    assert await store.bump_attempt("gone-1") == -1

    assert await world.redis.exists(world.settings.keyspace.record_key("gone-1")) == 0


async def _waiting_event() -> str:
    """An event on the thread of ``_STRANGER`` that its session took, the turn on it waiting; its id."""
    with bound_caller_identity(LINE.owner):
        result = await event_door_module.submit_event(
            LINE.route_name,
            ConversationEventSubmission(
                event=ConversationEvent(event_id="evt-1", kind="provider.update", payload={"n": 1}),
                wait_seconds=0,
                thread_id=_THREAD,
            ),
            LINE.owner,
            client_connected=_connected,
        )
    await poll_until(lambda: record_is(result.message_id, DeliveryStatus.SILENT))
    return result.message_id


async def _event_turn_deleted(world, sessions: _Sessions) -> dict[str, Any]:
    """An event's turn waiting on ``_THREAD`` behind its message's ended turn, the thread deleted with force.

    Returns the ``reply_to`` the event's input was handed with.
    """
    await world.routes(LINE)
    message_id = await _waiting_message(_STRANGER)
    sessions.end("s-1")
    event_id = await _waiting_event()
    result = await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)
    assert result["removed"] == 2
    assert await standing_records(world, [message_id, event_id]) == []
    return _handed(sessions, event_id)


@pytest.mark.parametrize("line", ["error", "unavailable"])
@in_virtual_time
async def test_the_line_owed_an_event_s_input_after_a_forced_delete_sends_nothing_and_writes_nothing(
    world, sessions, line
):
    reply_to = await _event_turn_deleted(world, sessions)
    assert reply_to["inbound_kind"] == "event"

    reply = _late_reply(reply_to, None, line)
    await session_replies_module.send_session_reply(reply)

    assert sessions.line_sent == []
    assert await standing_records(world, [reply.reply_id]) == []
    assert await _threads_in_the_route_index(world) == []
    await _settle()


@in_virtual_time
async def test_a_text_reply_owed_an_event_s_input_after_a_forced_delete_is_sent_and_recorded_as_the_event_s(
    world, sessions
):
    reply_to = await _event_turn_deleted(world, sessions)
    assert reply_to["inbound_kind"] == "event"

    reply = _late_reply(reply_to, "half an answer")
    await session_replies_module.send_session_reply(reply)

    assert sessions.line_sent == [reply.reply_id]
    record = await world.lua_env.store.get_record(reply.reply_id)
    assert record is not None
    assert (record.inbound_kind, record.turn_message_id, record.thread_id) == ("event", reply_to["message_id"], _THREAD)
    await _settle()


@in_virtual_time
async def test_the_address_s_next_message_after_a_forced_delete_and_its_late_line_opens_a_new_session(world, sessions):
    await world.routes(LINE)
    first = await _waiting_message(_STRANGER)
    await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)
    late = _late_reply(_handed(sessions, first), "half an answer")
    await session_replies_module.send_session_reply(late)
    again = await ops.delete_conversation_thread(LINE.route_name, _THREAD)
    assert again["removed"] == 1
    assert sessions.closed == [("s-1", True), ("s-1", True), ("s-1", False)]

    second = await _accepted(_STRANGER, "are you there?", "PID-second")
    await poll_until(lambda: record_is(second, DeliveryStatus.SILENT))

    assert sessions.entries == {(LINE.route_name, _STRANGER): "s-2"}
    assert [session_id for session_id, *_rest in sessions.inputs] == ["s-1", "s-2"]
    assert await standing_records(world, [first, late.reply_id, second]) == [second]
    assert [record["message_id"] for record in await _transcript(_THREAD)] == [second]
    sessions.end_turns()
    await _settle()


_SESSION_LINE = LINE.model_copy(update={"target_kind": "session", "target_name": "s-own"})


@pytest.mark.parametrize("force", [False, True])
@in_virtual_time
async def test_a_session_route_s_delete_waits_for_the_turn_and_closes_nothing(world, sessions, force):
    await world.routes(_SESSION_LINE)
    message_id = await _waiting_message(_STRANGER)

    with pytest.raises(ThreadBusyError):
        await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=force)
    assert await standing_records(world, [message_id]) == [message_id]

    sessions.end_turns()
    result = await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=force)

    assert result["removed"] == 1
    assert sessions.closed == []
    await _settle()


async def _own_thread_waiting(world) -> str:
    """P's own thread, the turn on it waiting."""
    await _waiting_message(P1)
    return person_thread_id(P)


async def _absorbed_thread_waiting(world) -> str:
    """The thread of Q, whom P absorbed while the turn on it waited."""
    await world.seed(person(Q, channel_address(LINE, Q1), channel_address(LINE, Q2)), state=False)
    await _waiting_message(Q1)
    assert (await world.link(Q, P)).person_id == P
    return person_thread_id(Q)


async def _route_thread_waiting(world) -> str:
    """A route thread only P wrote in, its message accepted while the target kept a thread per route."""
    await world.lua_env.manager.target_configs.upsert(
        TargetConversationConfig(target_kind=LINE.target_kind, target_name=LINE.target_name, multichannel=False)
    )
    await _waiting_message(P1)
    return route_thread_id(LINE.route_name, P1)


@pytest.mark.parametrize("waiting", [_own_thread_waiting, _absorbed_thread_waiting, _route_thread_waiting])
@in_virtual_time
async def test_an_erase_over_a_waiting_turn_s_thread_is_its_409_naming_the_session_at_once(world, sessions, waiting):
    await world.routes(LINE)
    await world.seed(person(P, channel_address(LINE, P1), channel_address(LINE, P2), age_days=1), state=False)
    thread = await waiting(world)
    assert sessions.entries == {(LINE.route_name, thread_address(thread)): "s-1"}
    began = _now()

    with pytest.raises(ConflictError) as refused:
        await ops.delete_conversation_person(P)

    assert str(refused.value) == (
        f"conversation person {P!r} is not erased while its session s-1 cannot be closed: a turn is running; stop the "
        "session's turn or close it with force, then retry the erase"
    )
    assert _now() - began < 1
    assert sessions.closed == []
    sessions.end_turns()
    await _settle()
    sessions.states["s-1"] = "idle"

    result = await ops.delete_conversation_person(P)

    assert (result["removed"], result["erased"]) == (1, True)
    assert sessions.closed == [("s-1", False)]


@in_virtual_time
async def test_an_erase_over_a_session_route_s_waiting_turn_waits_for_the_order(world, sessions):
    await world.routes(_SESSION_LINE)
    holder = person(P, channel_address(LINE, P1), channel_address(LINE, P2), age_days=1)
    await world.seed(holder.model_copy(update={"target_kind": "session", "target_name": "s-own"}), state=False)
    message_id = await _waiting_message(P1)

    with pytest.raises(ThreadBusyError):
        await ops.delete_conversation_person(P)

    assert sessions.closed == []
    assert await standing_records(world, [message_id]) == [message_id]
    sessions.end_turns()
    await _settle()
