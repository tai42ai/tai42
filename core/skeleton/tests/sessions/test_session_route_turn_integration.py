"""The route's turn around a route-delivered input's turn, on a REAL Postgres and Redis.

The holder opens the route's turn on the input before its files are placed, runs the kind on the input the route's
binding left with the thread's unseen lines, has the route hand the turn those lines as the last act before the kind
runs, and closes the route's turn at the turn's end over its value where it ended clean. A step of the opening that
fails writes the turn's ``error`` and ends it before the kind runs; a failed update ends the turn failed. An input
from no route, and one dropped before its turn, open none; a turn a take-over ends ``worker lost``, a ``waiting``
one and one lost before its kind ran — before or after its handing — among them, has what it held settled and its
handing taken back. A turn that ends before its kind runs, whichever way, leaves no handing of its message standing,
and the address's next message runs as its own turn, handed; where the owner cannot be bound, the session fails and
that next message runs in the address's next session, the owner bound there.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    Acknowledged,
    EngineState,
    FinalMessage,
    MessageFinalEvent,
    ResolvedInput,
    SessionRuntime,
    TurnUsage,
    UnseenLine,
    UsageEvent,
)
from tai42_contract.sessions import SessionInput
from tai42_kit.sessions.credentials import CredentialUnresolvedError
from tai42_kit.time_testing import park_until, poll_until, wait_reached
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.sessions import close_session, stop_session
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.sessions.actor import route_turns, turns
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS
from tai42_skeleton.sessions.log import LoggedEvent
from tai42_skeleton.sessions.route_turn import RouteBindingError, RouteTurnOpening, RouteTurnResuming

from .conftest import (
    SESSIONS_DOOR,
    RecordedRouteTurn,
    SentReplies,
    SessionWorld,
    hold_ended,
    holder_lost,
    taken_by_the_next_holder,
    turn_row,
    until_commands_done,
)

pytestmark = pytest.mark.integration

_MESSAGE = "m-1"

_REPLY_TO = {"route": "line", "address": "alice", "message_id": _MESSAGE}

_LINES = [
    UnseenLine(role="user", content="earlier"),
    UnseenLine(role="assistant", content="the operator's answer"),
]


async def _delivered(session_id: str, text: str, message_id: str = _MESSAGE) -> dict[str, Any]:
    with state_context(SESSIONS_DOOR):
        return await deliver_input(
            session_id, SessionInput(text=text), reply_to={**_REPLY_TO, "message_id": message_id}
        )


async def _turn_ended(world: SessionWorld, session_id: str) -> None:
    await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input")


async def test_the_kind_runs_on_the_input_the_route_left_with_the_lines_it_was_handed(
    world: SessionWorld, replies: SentReplies
) -> None:
    world.route_turns.injected = SessionInput(text="hi, with the status")
    world.route_turns.lines = list(_LINES)
    handed_at_the_turn: list[bool] = []
    turn = world.kind.turn

    def turn_seeing_the_handing(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        handed_at_the_turn.append(world.route_turns.opened[-1].handed)
        return turn(rt, turn_input)

    world.kind.turn = turn_seeing_the_handing  # type: ignore[method-assign]
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await _turn_ended(world, session_id)

    (opened,) = world.route_turns.opened
    opening = opened.opening
    assert isinstance(opening, RouteTurnOpening)
    assert (opening.session_id, opening.route_name, opening.message_id, opening.body) == (
        session_id,
        "line",
        _MESSAGE,
        SessionInput(text="hi"),
    )
    (handed,) = world.kind.inputs
    assert (handed.text, handed.unseen) == ("hi, with the status", _LINES)
    assert handed_at_the_turn == [True]
    (final,) = await world.events_named(session_id, "message.final")
    assert opened.closed == [("echo: hi, with the status", [f"session-{session_id}-{final.seq}"])]
    assert [(reply.session_id, reply.turn_message_id) for reply in replies.sent] == [(session_id, _MESSAGE)]


async def test_a_turn_s_structured_answer_is_its_value(world: SessionWorld, replies: SentReplies) -> None:
    async def turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        yield MessageFinalEvent(frame_id="f1", data=FinalMessage(text="first"))
        yield MessageFinalEvent(frame_id="f2", data=FinalMessage(text="done", structured={"status": "open"}))

    world.kind.turn = turn  # type: ignore[method-assign]
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await _turn_ended(world, session_id)

    (opened,) = world.route_turns.opened
    first, second = await world.events_named(session_id, "message.final")
    assert opened.closed == [
        ({"status": "open"}, [f"session-{session_id}-{first.seq}", f"session-{session_id}-{second.seq}"])
    ]


async def test_the_opening_reads_the_route_s_messages_whose_inputs_wait_untaken_on_the_queue(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    world.kind.hold_turn.clear()
    await _delivered(session_id, "first")
    await world.until_event(session_id, "turn.started")
    await _delivered(session_id, "second", "m-2")
    await world.send(session_id, "from no route")

    (opened,) = world.route_turns.opened
    assert isinstance(opened.opening, RouteTurnOpening)
    assert await opened.opening.read_queued() == frozenset({"m-2"})
    world.kind.hold_turn.set()
    await until_commands_done(world, session_id, "input", count=3)


async def test_an_input_from_no_route_opens_no_route_turn(world: SessionWorld) -> None:
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")

    assert world.route_turns.opened == []
    (handed,) = world.kind.inputs
    assert (handed.text, handed.unseen) == ("hi", [])
    await world.released(session_id)


@pytest.mark.parametrize(
    ("raised", "code"),
    [
        pytest.param(RouteBindingError("state binding injection failed: boom"), "state_binding_failed", id="binding"),
        pytest.param(ConnectionError("the record store went away"), "turn_failed", id="read"),
    ],
)
async def test_an_opening_that_fails_ends_the_turn_before_the_kind_runs(
    world: SessionWorld, replies: SentReplies, raised: BaseException, code: str
) -> None:
    world.route_turns.open_raises = raised
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await _turn_ended(world, session_id)

    assert world.kind.inputs == []
    (error,) = await world.events_named(session_id, "error")
    assert error.data == {"code": code, "message": str(raised)}
    assert [reply.line for reply in replies.sent] == ["error"]


async def test_a_handing_that_fails_is_taken_back_and_ends_the_turn_before_the_kind_runs(
    world: SessionWorld, replies: SentReplies
) -> None:
    world.route_turns.hand_raises = ConnectionError("the record is gone")
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await _turn_ended(world, session_id)

    assert world.kind.inputs == []
    (error,) = await world.events_named(session_id, "error")
    assert error.data == {"code": "turn_failed", "message": "the record is gone"}
    (opened,) = world.route_turns.opened
    assert (opened.handed, opened.closed) == (False, [(None, [])])
    assert world.route_turns.taken_back == [_MESSAGE]


async def test_a_turn_that_fails_closes_its_route_turn_with_no_value(world: SessionWorld, replies: SentReplies) -> None:
    async def failing_turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        yield MessageFinalEvent(frame_id="f1", data=FinalMessage(text="partial"))
        raise RuntimeError("the engine broke")

    world.kind.turn = failing_turn  # type: ignore[method-assign]
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await _turn_ended(world, session_id)

    (opened,) = world.route_turns.opened
    (final,) = await world.events_named(session_id, "message.final")
    assert opened.closed == [(None, [f"session-{session_id}-{final.seq}"])]


async def test_a_failed_update_ends_the_turn_failed(world: SessionWorld, replies: SentReplies) -> None:
    world.route_turns.close_raises = RouteBindingError("state binding update failed: boom")
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await _turn_ended(world, session_id)

    (error,) = await world.events_named(session_id, "error")
    assert error.data == {"code": "state_binding_failed", "message": "state binding update failed: boom"}
    (ended,) = await world.events_named(session_id, "turn.ended")
    assert ended.data["stopped"] is False
    assert [reply.text for reply in replies.sent] == ["echo: hi"]


async def test_an_input_dropped_before_its_turn_opens_no_route_turn(world: SessionWorld, replies: SentReplies) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    await world.turn_held(session_id, "first")
    await _delivered(session_id, "second")
    await close_session(session_id, force=True)
    await world.until_event(session_id, "input.dropped")
    await until_commands_done(world, session_id, "input", count=2)

    assert world.route_turns.opened == []
    await world.released(session_id)


async def _attached_idle(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
    return "idle"


async def test_a_turn_a_take_over_ends_worker_lost_has_its_handing_taken_back(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    world.kind.hold_turn.clear()
    await _delivered(session_id, "hi")
    await world.until_event(session_id, "turn.started")
    _, task = _HOLDERS[session_id]
    await holder_lost(session_id)
    world.kind.hold_turn.set()
    await hold_ended(task)

    world.kind.attach = _attached_idle  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await until_commands_done(world, session_id, "input")

    assert world.route_turns.taken_back == [_MESSAGE]
    (ended,) = await world.events_named(session_id, "turn.ended")
    assert ended.data["cause"] == "worker lost"


async def test_a_turn_a_take_over_ends_worker_lost_settles_what_it_held_on_its_replies_then_takes_back(
    world: SessionWorld, replies: SentReplies
) -> None:
    async def turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        yield MessageFinalEvent(frame_id="f1", data=FinalMessage(text="the answer"))
        await park_until(world.kind.hold_turn)

    world.kind.turn = turn  # type: ignore[method-assign]
    session_id = await world.opened()
    replies.session_id = session_id
    world.kind.hold_turn.clear()
    await _delivered(session_id, "hi")
    (final,) = await world.until_event(session_id, "message.final")
    _, task = _HOLDERS[session_id]
    await holder_lost(session_id)
    world.kind.hold_turn.set()
    await hold_ended(task)

    world.kind.attach = _attached_idle  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await until_commands_done(world, session_id, "input")

    assert world.route_turns.ends == [
        ("settle", _MESSAGE, [f"session-{session_id}-{final.seq}"]),
        ("take_back", _MESSAGE, []),
    ]
    (ended,) = await world.events_named(session_id, "turn.ended")
    assert ended.data["cause"] == "worker lost"


async def _attached_mid_turn(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
    return "mid_turn"


async def test_a_turn_another_holder_takes_up_mid_turn_closes_its_resumed_route_turn_over_its_value(
    world: SessionWorld, replies: SentReplies
) -> None:
    async def turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        world.kind.inputs.append(turn_input)
        if len(world.kind.inputs) == 1:
            await park_until(world.kind.hold_turn)
        yield MessageFinalEvent(frame_id="f1", data=FinalMessage(text="the answer"))

    world.kind.turn = turn  # type: ignore[method-assign]
    session_id = await world.opened()
    replies.session_id = session_id
    world.kind.hold_turn.clear()
    await _delivered(session_id, "hi")
    await world.until_event(session_id, "turn.started")
    await poll_until(lambda: len(world.kind.inputs) == 1)
    _, task = _HOLDERS[session_id]
    await holder_lost(session_id)
    await hold_ended(task)

    world.kind.attach = _attached_mid_turn  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await _turn_ended(world, session_id)

    (resumed,) = world.route_turns.resumed
    assert resumed.opening == RouteTurnResuming(session_id=session_id, route_name="line", message_id=_MESSAGE)
    (final,) = await world.events_named(session_id, "message.final")
    assert resumed.closed == [("the answer", [f"session-{session_id}-{final.seq}"])]
    assert world.route_turns.taken_back == []


async def test_a_turn_taken_up_mid_turn_whose_route_turn_cannot_resume_reads_its_answer_and_ends_failed(
    world: SessionWorld, replies: SentReplies
) -> None:
    async def turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        world.kind.inputs.append(turn_input)
        if len(world.kind.inputs) == 1:
            await park_until(world.kind.hold_turn)
        yield MessageFinalEvent(frame_id="f1", data=FinalMessage(text="the answer"))

    world.kind.turn = turn  # type: ignore[method-assign]
    world.route_turns.resume_raises = LookupError("route 'line' of the session's input no longer exists")
    session_id = await world.opened()
    replies.session_id = session_id
    world.kind.hold_turn.clear()
    await _delivered(session_id, "hi")
    await world.until_event(session_id, "turn.started")
    await poll_until(lambda: len(world.kind.inputs) == 1)
    _, task = _HOLDERS[session_id]
    await holder_lost(session_id)
    await hold_ended(task)

    world.kind.attach = _attached_mid_turn  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await _turn_ended(world, session_id)

    assert len(world.kind.inputs) == 2
    (error,) = await world.events_named(session_id, "error")
    assert error.data == {"code": "turn_failed", "message": "route 'line' of the session's input no longer exists"}
    assert [final.data["text"] for final in await world.events_named(session_id, "message.final")] == ["the answer"]
    assert [(reply.text, reply.line) for reply in replies.sent] == [("the answer", None)]
    assert (await turn_row(session_id, 1)).outcome == "error"
    assert (world.route_turns.resumed, world.route_turns.taken_back) == ([], [])


async def _taken_up_and_ended_while_its_route_turn_resumes(
    world: SessionWorld,
    replies: SentReplies,
    end: Callable[[SessionRuntime, str], Awaitable[None]],
    resume_fails: bool,
) -> str:
    """A turn taken up ``mid_turn`` that ``end`` reaches while its route's turn resumes; the session's id."""

    async def turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        world.kind.inputs.append(turn_input)
        await park_until(world.kind.hold_turn)
        yield MessageFinalEvent(frame_id="f1", data=FinalMessage(text="the answer"))
        yield UsageEvent(frame_id="f2", data=TurnUsage(input_tokens=3, output_tokens=5, cost_usd=0.25))

    runtimes: list[SessionRuntime] = []

    async def attached(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        runtimes.append(rt)
        return "mid_turn"

    world.kind.turn = turn  # type: ignore[method-assign]
    if resume_fails:
        world.route_turns.resume_raises = LookupError("route 'line' of the session's input no longer exists")
    session_id = await world.opened()
    replies.session_id = session_id
    world.kind.hold_turn.clear()
    await _delivered(session_id, "hi")
    await world.until_event(session_id, "turn.started")
    await poll_until(lambda: len(world.kind.inputs) == 1)
    _, task = _HOLDERS[session_id]
    await holder_lost(session_id)
    await hold_ended(task)

    world.kind.attach = attached  # type: ignore[method-assign]
    world.route_turns.hold_resume.clear()
    await taken_by_the_next_holder(session_id)
    await wait_reached(world.route_turns.resuming_reached, "the route turn's resume")
    interrupts = world.kind.calls.count("interrupt")
    await end(runtimes[0], session_id)
    await poll_until(lambda: world.kind.calls.count("interrupt") > interrupts)
    world.route_turns.hold_resume.set()
    await _turn_ended(world, session_id)
    return session_id


async def _turn_failed_errors(world: SessionWorld, session_id: str) -> int:
    return [error.data["code"] for error in await world.events_named(session_id, "error")].count("turn_failed")


async def _engine_ended(runtime: SessionRuntime, session_id: str) -> None:
    await runtime.engine_gone("process exited")


async def _stopped(runtime: SessionRuntime, session_id: str) -> None:
    await stop_session(session_id)


@pytest.mark.parametrize("resume_fails", [False, True], ids=["resumed", "resume-failed"])
async def test_a_turn_taken_up_mid_turn_whose_engine_ends_while_its_route_turn_resumes_never_reopens_the_kind_s_turn(
    world: SessionWorld, replies: SentReplies, resume_fails: bool
) -> None:
    session_id = await _taken_up_and_ended_while_its_route_turn_resumes(world, replies, _engine_ended, resume_fails)

    assert len(world.kind.inputs) == 1
    (ended,) = await world.events_named(session_id, "turn.ended")
    assert (ended.data["stopped"], ended.data.get("cause")) == (True, "engine gone")
    assert await world.events_named(session_id, "message.final") == []
    assert world.route_turns.taken_back == []
    assert await _turn_failed_errors(world, session_id) == (1 if resume_fails else 0)
    if resume_fails:
        assert world.route_turns.resumed == []
    else:
        (resumed,) = world.route_turns.resumed
        assert resumed.closed == [(None, [])]


@pytest.mark.parametrize("resume_fails", [False, True], ids=["resumed", "resume-failed"])
async def test_a_turn_taken_up_mid_turn_stopped_while_its_route_turn_resumes_reads_its_events_on_to_their_end(
    world: SessionWorld, replies: SentReplies, resume_fails: bool
) -> None:
    session_id = await _taken_up_and_ended_while_its_route_turn_resumes(world, replies, _stopped, resume_fails)

    assert len(world.kind.inputs) == 2
    (ended,) = await world.events_named(session_id, "turn.ended")
    assert (ended.data["stopped"], ended.data.get("cause")) == (True, None)
    (final,) = await world.events_named(session_id, "message.final")
    assert final.data["text"] == "the answer"
    assert [reply.text for reply in replies.sent] == ["the answer"]
    row = await turn_row(session_id, 1)
    assert (row.input_tokens, row.output_tokens, row.cost_usd) == (3, 5, 0.25)
    assert world.route_turns.taken_back == []
    assert await _turn_failed_errors(world, session_id) == (1 if resume_fails else 0)
    if resume_fails:
        assert world.route_turns.resumed == []
    else:
        (resumed,) = world.route_turns.resumed
        assert resumed.closed == [(None, [f"session-{session_id}-{final.seq}"])]


async def test_a_turn_whose_hold_ends_mid_turn_closes_its_route_turn_with_no_value(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    world.kind.hold_turn.clear()
    await _delivered(session_id, "hi")
    await poll_until(lambda: len(world.kind.inputs) == 1)
    _, task = _HOLDERS[session_id]

    await holder_lost(session_id)
    await hold_ended(task)

    (opened,) = world.route_turns.opened
    assert opened.closed == [(None, [])]
    world.kind.hold_turn.set()


async def test_a_route_turn_whose_end_reads_fail_is_closed_with_no_value(
    world: SessionWorld, replies: SentReplies, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def failing(session_id: str, turn: int) -> list[LoggedEvent]:
        raise ConnectionError("the session store went away")

    monkeypatch.setattr(route_turns, "turn_finals", failing)
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await world.until_holder_failed(caplog, session_id)

    (opened,) = world.route_turns.opened
    assert opened.closed == [(None, [])]


async def test_a_turn_stopped_while_its_route_turn_opens_never_reaches_the_kind(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    world.route_turns.hold_open.clear()
    await _delivered(session_id, "hi")
    await wait_reached(world.route_turns.opening_reached, "the route turn's opening")

    await stop_session(session_id)
    await until_commands_done(world, session_id, "stop")
    world.route_turns.hold_open.set()
    await _turn_ended(world, session_id)

    assert world.kind.inputs == []
    (ended,) = await world.events_named(session_id, "turn.ended")
    assert ended.data["stopped"] is True
    assert await world.events_named(session_id, "message.final") == []
    assert world.route_turns.taken_back == [_MESSAGE]
    (opened,) = world.route_turns.opened
    assert opened.closed == [(None, [])]


_GONE = "process exited"


def _preceded_once[**P, R](
    real: Callable[P, Awaitable[R]], before: Callable[[], Awaitable[None]]
) -> Callable[P, Awaitable[R]]:
    """``real``, whose first call runs ``before`` first; ``before`` may raise in its place."""
    calls: list[None] = []

    async def once(*args: P.args, **kwargs: P.kwargs) -> R:
        if not calls:
            calls.append(None)
            await before()
        return await real(*args, **kwargs)

    return once


def _raising(raised: BaseException) -> Callable[[], Awaitable[None]]:
    async def raise_it() -> None:
        raise raised

    return raise_it


def _ends_before_the_kind(world: SessionWorld, monkeypatch: pytest.MonkeyPatch, ending: str) -> None:
    """Have the first route-delivered input's turn end before its kind runs, as ``ending`` names."""
    gone = _engine_reported_gone(world)
    if ending == "credential_unresolved":
        resolve = _preceded_once(turns.resolve_credentials, _raising(CredentialUnresolvedError("no secret")))
        monkeypatch.setattr(turns, "resolve_credentials", resolve)
    elif ending == "binding":
        world.route_turns.open_raises = RouteBindingError("state binding injection failed: boom")
    elif ending == "read":
        world.route_turns.open_raises = ConnectionError("the record store went away")
    elif ending == "attachment":
        place = _preceded_once(turns.resolve_attachments, _raising(LookupError("stored media not found")))
        monkeypatch.setattr(turns, "resolve_attachments", place)
    elif ending == "engine gone before the call":
        monkeypatch.setattr(turns, "resolve_attachments", _preceded_once(turns.resolve_attachments, gone))
    elif ending == "started write":
        world.route_turns.hand_raises = ConnectionError("the record is gone")
    elif ending == "engine gone during the started write":
        monkeypatch.setattr(RecordedRouteTurn, "hand", _preceded_once(RecordedRouteTurn.hand, gone))
    else:
        raise AssertionError(ending)


def _engine_reported_gone(world: SessionWorld) -> Callable[[], Awaitable[None]]:
    async def report() -> None:
        await world.runtime.engine_gone(_GONE)

    return report


@pytest.mark.parametrize(
    ("ending", "first_handed", "taken_back"),
    [
        pytest.param("credential_unresolved", None, [], id="credential_unresolved"),
        pytest.param("binding", None, [], id="failed-injection"),
        pytest.param("read", None, [], id="failed-read"),
        pytest.param("attachment", False, [], id="attachment-not-placed"),
        pytest.param("engine gone before the call", True, [_MESSAGE], id="engine-gone-before-the-call"),
        pytest.param("started write", False, [_MESSAGE], id="started-write-failed"),
        pytest.param("engine gone during the started write", True, [_MESSAGE], id="engine-gone-in-the-started-write"),
    ],
)
async def test_a_turn_that_ends_before_its_kind_runs_leaves_no_handing_and_the_next_message_s_turn_is_handed(
    world: SessionWorld,
    replies: SentReplies,
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
    first_handed: bool | None,
    taken_back: list[str],
) -> None:
    _ends_before_the_kind(world, monkeypatch, ending)
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "first")
    await until_commands_done(world, session_id, "input")
    world.route_turns.open_raises = None
    world.route_turns.hand_raises = None

    await _delivered(session_id, "second", "m-2")
    await until_commands_done(world, session_id, "input", count=2)

    first = [turn for turn in world.route_turns.opened if turn.opening.message_id == _MESSAGE]
    assert [turn.handed for turn in first] == ([] if first_handed is None else [first_handed])
    assert world.route_turns.taken_back == taken_back
    (second,) = [turn for turn in world.route_turns.opened if turn.opening.message_id == "m-2"]
    assert second.handed is True
    assert [handed.text for handed in world.kind.inputs] == ["second"]


async def test_a_turn_whose_owner_cannot_be_bound_opens_no_route_turn_and_the_address_s_next_session_runs_handed(
    world: SessionWorld, replies: SentReplies, monkeypatch: pytest.MonkeyPatch
) -> None:
    unbound = _preceded_once(turns.rebuild_door_identity, _raising(IdentityBindError(door="engine", cause="disabled")))
    bindings: list[str] = []

    async def recorded(*args: Any, **kwargs: Any) -> Any:
        try:
            identity = await unbound(*args, **kwargs)
        except IdentityBindError:
            bindings.append("unbound")
            raise
        bindings.append("bound")
        return identity

    monkeypatch.setattr(turns, "rebuild_door_identity", recorded)
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "first")
    await world.until_event(session_id, "session.failed")
    await until_commands_done(world, session_id, "input")

    assert world.kind.inputs == []
    assert (world.route_turns.opened, world.route_turns.taken_back) == ([], [])
    (error,) = await world.events_named(session_id, "error")
    assert error.data["code"] == "owner_unbound"
    assert [reply.line for reply in replies.sent] == ["error"]

    second_id = await world.opened()
    replies.session_id = second_id
    await _delivered(second_id, "second", "m-2")
    await until_commands_done(world, second_id, "input")

    (second,) = world.route_turns.opened
    assert (second.opening.session_id, second.opening.message_id, second.handed) == (second_id, "m-2", True)
    assert [handed.text for handed in world.kind.inputs] == ["second"]
    assert world.route_turns.taken_back == []
    assert bindings == ["unbound", "bound"]


async def test_a_turn_whose_holder_is_lost_before_its_kind_runs_ends_worker_lost_with_its_handing_taken_back(
    world: SessionWorld, replies: SentReplies, monkeypatch: pytest.MonkeyPatch
) -> None:
    placing = asyncio.Event()
    released = asyncio.Event()

    async def placed_past_the_loss(held: Any, number: int, body: SessionInput) -> ResolvedInput:
        placing.set()
        await park_until(released)
        raise LookupError("the lost holder's files were never placed")

    monkeypatch.setattr(turns, "resolve_attachments", placed_past_the_loss)
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await wait_reached(placing, "the turn's files")
    _, task = _HOLDERS[session_id]
    await holder_lost(session_id)
    await hold_ended(task)

    world.kind.attach = _attached_idle  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await until_commands_done(world, session_id, "input")
    released.set()

    (ended,) = await world.events_named(session_id, "turn.ended")
    assert ended.data["cause"] == "worker lost"
    assert world.kind.inputs == []
    assert world.route_turns.ends == [("settle", _MESSAGE, []), ("take_back", _MESSAGE, [])]


async def test_a_turn_whose_holder_is_lost_after_its_handing_and_before_its_kind_runs_ends_worker_lost_taken_back(
    world: SessionWorld, replies: SentReplies, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed = asyncio.Event()
    released = asyncio.Event()
    hand = turns.hand_route_turn

    async def handed_past_the_loss(*args: Any) -> ResolvedInput:
        resolved = await hand(*args)
        handed.set()
        await park_until(released)
        return resolved

    monkeypatch.setattr(turns, "hand_route_turn", handed_past_the_loss)
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await wait_reached(handed, "the turn's handing")
    _, task = _HOLDERS[session_id]
    await holder_lost(session_id)
    await hold_ended(task)

    world.kind.attach = _attached_idle  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await until_commands_done(world, session_id, "input")
    released.set()
    monkeypatch.setattr(turns, "hand_route_turn", hand)
    await _delivered(session_id, "again", "m-2")
    await until_commands_done(world, session_id, "input", count=2)

    first_end, second_end = await world.events_named(session_id, "turn.ended")
    assert first_end.data["cause"] == "worker lost"
    assert second_end.data.get("cause") is None
    assert [turn.handed for turn in world.route_turns.opened if turn.opening.message_id == _MESSAGE] == [True]
    assert world.route_turns.ends == [("settle", _MESSAGE, []), ("take_back", _MESSAGE, [])]
    assert [handed_input.text for handed_input in world.kind.inputs] == ["again"]


async def _record_waiting(session_id: str) -> None:
    """The session's record reads ``waiting``, as a turn with a pending ask leaves it."""
    async with skeleton_transaction() as conn:
        await conn.execute("UPDATE sessions SET state = 'waiting' WHERE id = %s", (session_id,))


async def test_a_waiting_turn_a_take_over_ends_worker_lost_settles_then_takes_back_and_the_next_message_is_handed(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    world.kind.hold_turn.clear()
    await _delivered(session_id, "hi")
    await poll_until(lambda: len(world.kind.inputs) == 1)
    _, task = _HOLDERS[session_id]
    await holder_lost(session_id)
    world.kind.hold_turn.set()
    await hold_ended(task)
    await _record_waiting(session_id)

    world.kind.attach = _attached_idle  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await until_commands_done(world, session_id, "input")
    await _delivered(session_id, "again", "m-2")
    await until_commands_done(world, session_id, "input", count=2)

    first_end, second_end = await world.events_named(session_id, "turn.ended")
    assert first_end.data["cause"] == "worker lost"
    assert second_end.data.get("cause") is None
    assert world.route_turns.ends == [("settle", _MESSAGE, []), ("take_back", _MESSAGE, [])]
    second = world.route_turns.opened[-1]
    assert (second.opening.message_id, second.handed) == ("m-2", True)
