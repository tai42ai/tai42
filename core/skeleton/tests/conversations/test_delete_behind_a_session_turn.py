"""A thread delete and a person erase that meet a session's turn holding the thread's order while an ask waits.

The message is accepted at the real door and its turn scheduled for real, so the thread's order is held to the end of
the session's turn; the delete and the erase are the real operations. The sessions are faked at the hand-over, at the
close and at the read of what they owe: a forced close ends the turn, and what an ended turn owes its address, a
message's line or the final of a turn the engine opened, is the real reply, its record written into the thread and its
send recorded.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest
from tai42_contract.conversations import TargetConversationConfig
from tai42_contract.errors import UnavailableError
from tai42_contract.sessions import SessionOrigin, SessionRecord
from tai42_kit.time_testing import in_virtual_time, park_until, poll_until

from tai42_skeleton.conversations import session_replies as session_replies_module
from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.caps import ThreadBusyError, get_turn_caps
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.thread_ids import thread_address
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.conversations import thread_sessions as thread_sessions_module
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim
from tai42_skeleton.sessions.address_reply import SessionReply
from tai42_skeleton.sessions.event_wait import WaitBoundPassedError

from .conftest import _fake_bind, _settle, admit_every_use, hold_thread_turn, record_is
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

    An ended turn owes its address a line, and a stopped engine turn its final, where the test says so: ``line_delay``
    seconds after the end it is sent, or with ``None`` only by the test's own ``send_line`` or ``send_engine_final``.
    Each wait for what a session owes is recorded with whether it read the engine's turns. The map's open passes over
    an ended session, as the real one does; what a session owes is listed from the fake's owed lines and finals, by
    route and by origin.
    """

    def __init__(self) -> None:
        super().__init__()
        self.entries: dict[tuple[str, str], str] = {}
        self.origins: dict[str, tuple[str, str]] = {}
        self.states: dict[str, str] = {}
        self.closed: list[tuple[str, bool]] = []
        self.state_after_close = "closed"
        self.stopped_turn_owes_a_line = False
        self.line_delay: float | None = 0
        self.line_sent: list[str] = []
        self.line_tasks: list[asyncio.Task[None]] = []
        self.owed: dict[str, set[str]] = {}
        self.stopped_engine_turn_owes_a_final = False
        self.engine_final_owed: set[str] = set()
        self.waits: list[tuple[str, bool]] = []
        self._ended: dict[str, asyncio.Event] = {}
        self._answered: dict[str, asyncio.Event] = {}
        self._taken: dict[str, tuple[str, dict[str, Any]]] = {}

    def entry(self, route_name: str, key: str) -> str:
        """The session the key of ``route_name`` goes to, opened idle where it had none."""
        if (route_name, key) not in self.entries:
            self._open((route_name, key))
        return self.entries[route_name, key]

    def _open(self, origin: tuple[str, str]) -> None:
        """Point the key's entry at a new session, idle and opened for it."""
        session_id = f"s-{len(self.origins) + 1}"
        self.entries[origin] = session_id
        self.origins[session_id] = origin
        self.states[session_id] = "idle"

    async def record_key_session_opened(self, agent: str, claim: RecordKeyClaim) -> str:
        if self.states[self.entry(claim.name, claim.key)] in {"closing", "closed"}:
            self._open((claim.name, claim.key))
        return self.entry(claim.name, claim.key)

    async def deliver_input(self, session_id: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.states[session_id] = "waiting"
        self._ended[session_id] = asyncio.Event()
        taken = await super().deliver_input(session_id, *args, **kwargs)
        taken = {**taken, "input_id": f"in-{len(self.inputs)}"}
        self._taken[session_id] = (taken["input_id"], kwargs["reply_to"])
        return taken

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
        if force and self.stopped_turn_owes_a_line and self.states[record.id] == "waiting":
            self.owe_line(record.id)
        if force and self.stopped_engine_turn_owes_a_final and self.states[record.id] == "running":
            self.owe_engine_final(record.id, "build finished")
        self.states[record.id] = self.state_after_close
        self.end(record.id)
        return {}

    async def route_unanswered_input_messages(self, route_name: str) -> dict[str, frozenset[str]]:
        return {
            session_id: frozenset(messages)
            for session_id, messages in self.owed.items()
            if messages and self._taken[session_id][1]["route"] == route_name
        }

    async def pending_engine_turn_sessions(self, origin: SessionOrigin) -> frozenset[str]:
        key = (origin.record.name, origin.key)
        return frozenset(session_id for session_id in self.engine_final_owed if self.origins[session_id] == key)

    async def until_owed_replies_sent(
        self, session_id: str, message_ids: frozenset[str], *, engine_turns: bool, bound_seconds: float
    ) -> None:
        self.waits.append((session_id, engine_turns))
        line_owed = bool(self.owed.get(session_id, set()) & message_ids)
        if not line_owed and not (engine_turns and session_id in self.engine_final_owed):
            return
        try:
            async with asyncio.timeout(bound_seconds):
                await park_until(self._answered[session_id])
        except TimeoutError as exc:
            raise WaitBoundPassedError(f"the wait on session {session_id} passed its bound") from exc

    def line_id(self, session_id: str) -> str:
        """The id of the record of the line the session owes its message."""
        input_id, _reply_to = self._taken[session_id]
        return f"session-{session_id}-input-{input_id}"

    def owe_line(self, session_id: str) -> None:
        """The session's message is owed the ``error`` line from now until it is sent."""
        _input_id, reply_to = self._taken[session_id]
        self.owed[session_id] = {reply_to["message_id"]}
        self._answered[session_id] = asyncio.Event()
        if self.line_delay is not None:
            self.line_tasks.append(asyncio.create_task(self._send_line_after(self.line_delay, session_id)))

    async def _send_line_after(self, delay: float, session_id: str) -> None:
        await asyncio.sleep(delay)
        await self.send_line(session_id)

    async def send_line(self, session_id: str) -> None:
        _input_id, reply_to = self._taken[session_id]
        await session_replies_module.send_session_reply(
            SessionReply(
                reply_id=self.line_id(session_id),
                route_name=reply_to["route"],
                address=reply_to["address"],
                text=None,
                line="error",
                turn_message_id=reply_to["message_id"],
            )
        )
        self.owed[session_id].clear()
        self._answered[session_id].set()

    def engine_final_id(self, session_id: str) -> str:
        """The id of the record of the final the session's engine turn owes its origin."""
        return f"session-{session_id}-40"

    def owe_engine_final(self, session_id: str, text: str) -> None:
        """The session's engine turn owes its origin the final ``text`` from now until it is sent."""
        self.engine_final_owed.add(session_id)
        self._answered[session_id] = asyncio.Event()
        if self.line_delay is not None:
            self.line_tasks.append(
                asyncio.create_task(self._send_engine_final_after(self.line_delay, session_id, text))
            )

    async def _send_engine_final_after(self, delay: float, session_id: str, text: str) -> None:
        await asyncio.sleep(delay)
        await self.send_engine_final(session_id, text)

    async def send_engine_final(self, session_id: str, text: str) -> None:
        route_name, key = self.origins[session_id]
        await session_replies_module.send_session_reply(
            SessionReply(
                reply_id=self.engine_final_id(session_id),
                route_name=route_name,
                address=key,
                text=text,
                engine_originated=True,
                session_id=session_id,
            )
        )
        self.engine_final_owed.discard(session_id)
        self._answered[session_id].set()


@pytest.fixture
def sessions(world, monkeypatch) -> _Sessions:
    fake = _Sessions()
    serve_sessions(monkeypatch, fake)
    monkeypatch.setattr(route_identity_module, "bind_execution_identity", _fake_bind)
    monkeypatch.setattr(route_identity_module, "check_act", admit_every_use)
    for name in (
        "map_entry",
        "reached_session",
        "close_reached",
        "route_unanswered_input_messages",
        "pending_engine_turn_sessions",
        "until_owed_replies_sent",
    ):
        monkeypatch.setattr(thread_sessions_module, name, getattr(fake, name))

    async def line_delivered(reply_id: str) -> None:
        fake.line_sent.append(reply_id)

    monkeypatch.setattr(session_replies_module, "deliver", line_delivered)
    return fake


async def _all_settled(sessions: _Sessions) -> None:
    """The spawned turns ended and every owed reply's task done, a failed one raised."""
    await asyncio.gather(*sessions.line_tasks)
    await _settle()


async def _accepted(address: str, text: str, provider_id: str) -> str:
    """A message of ``address`` accepted on ``line``; its id."""
    return await turn_module.accept(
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


async def _listed_threads(world) -> list[str]:
    """The threads of the route ``line``."""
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


@pytest.mark.parametrize("delay", [0, 0.01, 0.05])
@in_virtual_time
async def test_a_forced_delete_waits_for_the_line_the_stopped_turn_owes_and_forgets_it_with_the_thread(
    world, sessions, delay
):
    sessions.stopped_turn_owes_a_line = True
    sessions.line_delay = delay
    await world.routes(LINE)
    message_id = await _waiting_message(_STRANGER)

    result = await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)

    line_id = sessions.line_id("s-1")
    assert sessions.line_sent == [line_id]
    await _all_settled(sessions)
    assert await standing_records(world, [message_id, line_id]) == []
    assert result["removed"] == 2
    assert sessions.waits == [("s-1", False)]
    assert {session_id for session_id, _force in sessions.closed} == {"s-1"}
    again = await ops.delete_conversation_thread(LINE.route_name, _THREAD)
    assert again["removed"] == 0


@in_virtual_time
async def test_a_forced_delete_whose_session_never_answers_is_the_503_naming_it_and_a_retry_finishes_it(
    world, sessions
):
    sessions.stopped_turn_owes_a_line = True
    sessions.line_delay = None
    await world.routes(LINE)
    message_id = await _waiting_message(_STRANGER)

    with pytest.raises(UnavailableError, match="session s-1 still owes its address a reply"):
        await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)

    assert await standing_records(world, [message_id]) == [message_id]
    assert sessions.closed == [("s-1", True), ("s-1", True)]
    await sessions.send_line("s-1")

    result = await ops.delete_conversation_thread(LINE.route_name, _THREAD)

    assert result["removed"] == 2
    assert await standing_records(world, [message_id, sessions.line_id("s-1")]) == []
    await _all_settled(sessions)


@in_virtual_time
async def test_a_message_accepted_while_a_forced_delete_waits_is_the_409_and_a_retry_forgets_it_with_its_reply(
    world, sessions
):
    sessions.stopped_turn_owes_a_line = True
    sessions.line_delay = 3
    await world.routes(LINE)
    first = await _waiting_message(_STRANGER)
    first_line = sessions.line_id("s-1")
    delete = asyncio.create_task(ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True))
    await asyncio.sleep(1)
    assert not delete.done()

    second = await _accepted(_STRANGER, "are you there?", "PID-second")

    with pytest.raises(ConflictError, match="has a turn in flight; retry once it drains"):
        await delete
    assert sessions.closed == [("s-1", True), ("s-1", True)]
    assert sessions.line_sent == [first_line]
    assert await standing_records(world, [first, second, first_line]) == [first, second, first_line]
    await poll_until(lambda: record_is(second, DeliveryStatus.SILENT))

    again = await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)

    await _all_settled(sessions)
    second_line = sessions.line_id("s-2")
    assert sessions.line_sent == [first_line, second_line]
    assert sessions.closed[2:] == [("s-2", True), ("s-2", True)]
    assert again["removed"] == 4
    assert await standing_records(world, [first, first_line, second, second_line]) == []
    assert await _listed_threads(world) == []


async def _second_message_turned_by_a_new_session(sessions: _Sessions) -> str:
    """The stranger's next message, taken by the new session ``s-2``, its turn ended; its id."""
    second = await _accepted(_STRANGER, "are you there?", "PID-second")
    await poll_until(lambda: record_is(second, DeliveryStatus.SILENT))
    assert sessions.entries[LINE.route_name, _STRANGER] == "s-2"
    sessions.end("s-2")
    sessions.states["s-2"] = "idle"
    return second


@in_virtual_time
async def test_a_forced_delete_retried_after_the_address_moved_to_a_new_session_waits_for_the_first_session_s_line(
    world, sessions
):
    sessions.stopped_turn_owes_a_line = True
    sessions.line_delay = None
    await world.routes(LINE)
    first = await _waiting_message(_STRANGER)
    with pytest.raises(UnavailableError, match="session s-1 still owes its address a reply"):
        await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)
    second = await _second_message_turned_by_a_new_session(sessions)

    with pytest.raises(UnavailableError, match="session s-1 still owes its address a reply"):
        await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)

    assert await standing_records(world, [first, second]) == [first, second]
    assert await _listed_threads(world) == [_THREAD]
    assert sessions.waits == [("s-1", False), ("s-1", False)]
    assert sessions.closed == [("s-1", True), ("s-1", True), ("s-2", True), ("s-2", True)]
    await sessions.send_line("s-1")

    again = await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)

    assert again["removed"] == 3
    assert await standing_records(world, [first, second, sessions.line_id("s-1")]) == []
    assert await _listed_threads(world) == []
    await _all_settled(sessions)


@in_virtual_time
async def test_a_forced_delete_retried_after_the_address_moved_waits_for_the_first_session_s_engine_final(
    world, sessions
):
    sessions.stopped_engine_turn_owes_a_final = True
    sessions.line_delay = None
    await world.routes(LINE)
    first = await _waiting_message(_STRANGER)
    sessions.end_turns()
    await _settle()
    sessions.states["s-1"] = "running"
    with pytest.raises(UnavailableError, match="session s-1 still owes its address a reply"):
        await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)
    second = await _second_message_turned_by_a_new_session(sessions)

    with pytest.raises(UnavailableError, match="session s-1 still owes its address a reply"):
        await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)

    assert await standing_records(world, [first, second]) == [first, second]
    assert sessions.waits == [("s-1", True), ("s-1", True)]
    await sessions.send_engine_final("s-1", "build finished")

    again = await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)

    assert again["removed"] == 3
    assert await standing_records(world, [first, second, sessions.engine_final_id("s-1")]) == []
    assert await _listed_threads(world) == []
    await _all_settled(sessions)


@pytest.mark.parametrize("delay", [0, 0.05])
@in_virtual_time
async def test_a_forced_delete_waits_for_the_final_the_stopped_engine_turn_sends_and_forgets_it_with_the_thread(
    world, sessions, delay
):
    sessions.stopped_engine_turn_owes_a_final = True
    sessions.line_delay = delay
    await world.routes(LINE)
    message_id = await _waiting_message(_STRANGER)
    sessions.end_turns()
    await _settle()
    sessions.states["s-1"] = "running"

    result = await ops.delete_conversation_thread(LINE.route_name, _THREAD, force=True)

    await _all_settled(sessions)
    final_id = sessions.engine_final_id("s-1")
    assert sessions.line_sent == [final_id]
    assert result["removed"] == 2
    assert await standing_records(world, [message_id, final_id]) == []
    assert await _listed_threads(world) == []
    assert sessions.waits == [("s-1", True)]


_SESSION_LINE = LINE.model_copy(update={"target_kind": "session", "target_name": "s-own"})


@in_virtual_time
async def test_a_session_route_s_delete_waits_for_the_line_the_ended_turn_owes(world, sessions):
    sessions.line_delay = 0.05
    await world.routes(_SESSION_LINE)
    message_id = await _waiting_message(_STRANGER)
    sessions.owe_line("s-own")
    sessions.end_turns()

    result = await ops.delete_conversation_thread(LINE.route_name, _THREAD)

    await _all_settled(sessions)
    assert result["removed"] == 2
    assert await standing_records(world, [message_id, sessions.line_id("s-own")]) == []
    assert sessions.waits == [("s-own", False)]
    assert sessions.closed == []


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
async def test_an_erase_waits_for_the_line_a_thread_s_session_owes(world, sessions):
    sessions.line_delay = 0.05
    await world.routes(LINE)
    await world.seed(person(P, channel_address(LINE, P1), channel_address(LINE, P2), age_days=1), state=False)
    await _own_thread_waiting(world)
    sessions.owe_line("s-1")
    sessions.end_turns()
    sessions.states["s-1"] = "idle"

    result = await ops.delete_conversation_person(P)

    await _all_settled(sessions)
    assert (result["removed"], result["erased"]) == (2, True)
    message_id = sessions.inputs[0][2]["message_id"]
    assert await standing_records(world, [message_id, sessions.line_id("s-1")]) == []
    assert sessions.waits == [("s-1", False)]


@in_virtual_time
async def test_an_erase_waits_for_the_line_a_session_the_address_moved_on_from_owes(world, sessions):
    sessions.line_delay = 0.05
    await world.routes(LINE)
    await world.seed(person(P, channel_address(LINE, P1), channel_address(LINE, P2), age_days=1), state=False)
    await _own_thread_waiting(world)
    sessions.owe_line("s-1")
    sessions.end_turns()
    sessions.states["s-1"] = "closed"
    second = await _accepted(P1, "are you there?", "PID-second")
    await poll_until(lambda: record_is(second, DeliveryStatus.SILENT))
    assert sessions.entries[LINE.route_name, thread_address(person_thread_id(P))] == "s-2"
    sessions.end("s-2")
    sessions.states["s-2"] = "idle"

    result = await ops.delete_conversation_person(P)

    await _all_settled(sessions)
    assert (result["removed"], result["erased"]) == (3, True)
    first = sessions.inputs[0][2]["message_id"]
    assert await standing_records(world, [first, second, sessions.line_id("s-1")]) == []
    assert sessions.waits == [("s-1", False)]
    assert sessions.closed == [("s-2", False)]


@in_virtual_time
async def test_a_message_accepted_while_an_erase_s_route_thread_wait_runs_is_its_409_and_nothing_is_torn_down(
    world, sessions
):
    sessions.line_delay = 3
    await world.routes(LINE)
    await world.seed(person(P, channel_address(LINE, P1), channel_address(LINE, P2), age_days=1), state=False)
    thread = await _route_thread_waiting(world)
    first = sessions.inputs[0][2]["message_id"]
    line_id = sessions.line_id("s-1")
    sessions.owe_line("s-1")
    sessions.end_turns()
    sessions.states["s-1"] = "idle"
    erase = asyncio.create_task(ops.delete_conversation_person(P))
    await asyncio.sleep(1)
    assert not erase.done()

    second = await _accepted(P1, "are you there?", "PID-second")

    with pytest.raises(ConflictError, match=re.escape(f"has a turn in flight in thread {thread!r}")):
        await erase
    assert await world.lua_env.manager.persons.is_erasing(P) is False
    assert sessions.line_sent == [line_id]
    assert await standing_records(world, [first, second, line_id]) == [first, second, line_id]
    await poll_until(lambda: record_is(second, DeliveryStatus.SILENT))
    sessions.end_turns()
    await _all_settled(sessions)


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
