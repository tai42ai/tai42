"""The route's turn around a route-delivered input's turn, on a REAL Postgres and Redis.

The holder opens the route's turn on the input before its ``turn.started`` write, writes the input the route shaped and
the binding it runs under on the input record in that write, runs the kind on that input with the thread's unseen
lines, has the route hand the turn those lines as the last act before the kind runs, and applies the binding's updates
at the turn's end over its value where it ended clean, then settles what they held. A take-up hands the kind the stored
input and applies the stored binding. A step of the opening that fails writes the turn's ``error`` and ends it before
the kind runs; a failed update ends the turn failed. An input from no route, and one dropped before its turn, open
none, a dropped one's handing taken back; a turn a take-over ends ``worker lost``, a ``waiting`` one and one lost
before its kind ran — before or after its handing — among them, has what its binding held settled and its handing taken
back. A turn that ends before its kind
runs, whichever way, leaves no handing of its message standing, and the address's next message runs as its own turn,
handed; where the owner cannot be bound, the session fails and that next message runs in the address's next session,
the owner bound there.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    Acknowledged,
    EngineState,
    ErrorEvent,
    FinalMessage,
    KindFailure,
    MessageFinalEvent,
    ResolvedInput,
    SessionRuntime,
    UnseenLine,
)
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateAttach, StateBinding, StateContext, StateUpdate, SubjectCandidates
from tai42_kit.interactions.start_program import StartProgramError
from tai42_kit.sessions.credentials import CredentialUnresolvedError
from tai42_kit.time_testing import park_until, poll_until, wait_reached
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.conversations import working_signal
from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.sessions import close_session, stop_session
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.sessions.actor import asks, route_turns, turns
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS
from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding, InputBindingError
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine
from tai42_skeleton.sessions.inputs import input_of_turn
from tai42_skeleton.sessions.log import LoggedEvent
from tai42_skeleton.sessions.route_turn import RouteTurnOpening

from .._fakes.settled_attaches import settled
from .conftest import (
    SESSIONS_DOOR,
    RecordedRouteTurn,
    SentReplies,
    SessionWorld,
    call_held_between,
    hold_ended,
    holder_lost,
    notifications_on_the_real_redis,
    taken_by_the_next_holder,
    turn_row,
    until_commands_done,
)

pytestmark = pytest.mark.integration

_MESSAGE = "m-1"

_REPLY_TO = {"route": "line", "address": "alice", "message_id": _MESSAGE, "inbound_kind": "message"}

_LINES = [
    ShapedLine(role="user", content="earlier"),
    ShapedLine(role="assistant", content="the operator's answer"),
]

# A binding holding one update for the reply's outcome, under the route's context of the address's thread.
_HELD = InputBinding(
    attaches=settled(
        StateBinding(states=[StateAttach(state="status", updates=[StateUpdate(template_jq="mark", on="outcome")])])
    ),
    state_context=StateContext(
        door="channel:line",
        candidates=SubjectCandidates(target_kind="session", target_name="s-1"),
        thread="bridge:line:alice",
        turn_id=_MESSAGE,
    ),
)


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
    world.route_turns.injected = ShapedInput(text="hi, with the status", unseen=list(_LINES))
    world.route_turns.binding = _HELD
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
    assert (handed.text, handed.unseen) == (
        "hi, with the status",
        [UnseenLine(role="user", content="earlier"), UnseenLine(role="assistant", content="the operator's answer")],
    )
    assert handed_at_the_turn == [True]
    row = await input_of_turn(session_id, 1)
    assert row is not None
    assert (row.text, row.attachments, row.shaped, row.binding) == ("hi", [], opened.input, _HELD)
    (final,) = await world.events_named(session_id, "message.final")
    bound = BoundInput(_HELD, opened.input)
    assert world.route_turns.applied == [(bound, "echo: hi, with the status", row.input_id, True)]
    assert world.route_turns.ends == [("settle", _MESSAGE, [f"session-{session_id}-{final.seq}"])]
    assert [(reply.session_id, reply.turn_message_id) for reply in replies.sent] == [(session_id, _MESSAGE)]


async def test_the_route_s_turn_is_opened_before_the_turn_starts(world: SessionWorld, replies: SentReplies) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    world.route_turns.hold_open.clear()
    delivering = asyncio.create_task(_delivered(session_id, "hi"))
    await wait_reached(world.route_turns.opening_reached, "the route turn's opening")

    names_while_opening = await world.event_names(session_id)
    world.route_turns.hold_open.set()
    delivered = await delivering
    await _turn_ended(world, session_id)

    assert "turn.started" not in names_while_opening
    assert delivered["turn"] == 1
    assert [handed.text for handed in world.kind.inputs] == ["hi"]


async def test_a_turn_s_structured_answer_is_its_value(world: SessionWorld, replies: SentReplies) -> None:
    async def turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        yield MessageFinalEvent(frame_id="f1", data=FinalMessage(text="first"))
        yield MessageFinalEvent(frame_id="f2", data=FinalMessage(text="done", structured={"status": "open"}))

    world.kind.turn = turn  # type: ignore[method-assign]
    world.route_turns.binding = _HELD
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await _turn_ended(world, session_id)

    first, second = await world.events_named(session_id, "message.final")
    assert [value for _, value, _, _ in world.route_turns.applied] == [{"status": "open"}]
    assert world.route_turns.ends == [
        ("settle", _MESSAGE, [f"session-{session_id}-{first.seq}", f"session-{session_id}-{second.seq}"])
    ]


_UNHELD = InputBinding(
    attaches=settled(StateBinding(states=[StateAttach(state="status", updates=[StateUpdate(template_jq="mark")])])),
    state_context=_HELD.state_context,
)


@pytest.mark.parametrize(
    ("binding", "applies"),
    [
        pytest.param(None, 0, id="no binding"),
        pytest.param(_UNHELD, 1, id="no update held"),
        pytest.param(_HELD, 1, id="an update held"),
    ],
)
async def test_every_turn_s_end_reaches_the_route_with_its_replies_whatever_its_binding_holds(
    world: SessionWorld, replies: SentReplies, binding: InputBinding | None, applies: int
) -> None:
    world.route_turns.binding = binding
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await _turn_ended(world, session_id)

    assert len(world.route_turns.applied) == applies
    (final,) = await world.events_named(session_id, "message.final")
    assert world.route_turns.ends == [("settle", _MESSAGE, [f"session-{session_id}-{final.seq}"])]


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
    row = await input_of_turn(session_id, 1)
    assert row is not None
    assert (row.shaped, row.binding) == (None, None)
    await world.released(session_id)


@pytest.mark.parametrize(
    ("raised", "code"),
    [
        pytest.param(InputBindingError("state binding injection failed: boom"), "state_binding_failed", id="binding"),
        pytest.param(StartProgramError("start_expr error: boom"), "start_program_failed", id="start program"),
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
    assert [name for name in await world.event_names(session_id) if name in {"turn.started", "error"}] == [
        "turn.started",
        "error",
    ]
    (error,) = await world.events_named(session_id, "error")
    assert error.data == {"code": code, "message": str(raised), "fails_turn": True}
    turn = await turn_row(session_id, 1)
    assert (turn.outcome, turn.error) == ("error", str(raised))
    assert [reply.line for reply in replies.sent] == ["error"]
    row = await input_of_turn(session_id, 1)
    assert row is not None
    assert (row.shaped, row.binding) == (None, None)


async def test_a_start_program_that_builds_no_input_drops_it_with_no_turn_and_sends_nothing(
    world: SessionWorld, replies: SentReplies
) -> None:
    world.route_turns.builds_none = True
    session_id = await world.opened()
    replies.session_id = session_id
    answer = await _delivered(session_id, "hi")
    (dropped,) = await world.until_event(session_id, "input.dropped")
    await until_commands_done(world, session_id, "input")
    world.route_turns.builds_none = False

    await _delivered(session_id, "second", "m-2")
    await _turn_ended(world, session_id)

    assert dropped.data["cause"] == "no input"
    assert (dropped.data["input_id"], dropped.turn) == (answer["input_id"], 0)
    assert [turn.opening.message_id for turn in world.route_turns.opened] == ["m-2"]
    assert [handed.text for handed in world.kind.inputs] == ["second"]
    (started,) = await world.events_named(session_id, "turn.started")
    assert started.data["input_id"] != answer["input_id"]
    assert [(reply.text, reply.line) for reply in replies.sent] == [("echo: second", None)]
    assert world.route_turns.taken_back == [_MESSAGE]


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
    assert error.data == {"code": "turn_failed", "message": "the record is gone", "fails_turn": True}
    (opened,) = world.route_turns.opened
    assert opened.handed is False
    assert world.route_turns.taken_back == [_MESSAGE]


async def test_a_turn_that_fails_applies_no_update_and_settles_what_it_held(
    world: SessionWorld, replies: SentReplies
) -> None:
    async def failing_turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        yield MessageFinalEvent(frame_id="f1", data=FinalMessage(text="partial"))
        raise RuntimeError("the engine broke")

    world.kind.turn = failing_turn  # type: ignore[method-assign]
    world.route_turns.binding = _HELD
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await _turn_ended(world, session_id)

    (final,) = await world.events_named(session_id, "message.final")
    assert world.route_turns.applied == []
    assert world.route_turns.ends == [("settle", _MESSAGE, [f"session-{session_id}-{final.seq}"])]


async def test_a_turn_its_kind_fails_after_its_final_sends_it_and_applies_no_update(
    world: SessionWorld, replies: SentReplies
) -> None:
    async def failing_turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        yield MessageFinalEvent(frame_id="f1", data=FinalMessage(text="partial"))
        yield ErrorEvent(data=KindFailure(code="engine_error", message="the engine broke", fails_turn=True))

    world.kind.turn = failing_turn  # type: ignore[method-assign]
    world.route_turns.binding = _HELD
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await _turn_ended(world, session_id)

    (final,) = await world.events_named(session_id, "message.final")
    assert [(reply.text, reply.line) for reply in replies.sent] == [("partial", None)]
    assert world.route_turns.applied == []
    assert world.route_turns.ends == [("settle", _MESSAGE, [f"session-{session_id}-{final.seq}"])]


async def test_a_failed_update_ends_the_turn_failed(world: SessionWorld, replies: SentReplies) -> None:
    world.route_turns.binding = _HELD
    world.route_turns.apply_raises = InputBindingError("state binding update failed: boom")
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await _turn_ended(world, session_id)

    (error,) = await world.events_named(session_id, "error")
    assert error.data == {
        "code": "state_binding_failed",
        "message": "state binding update failed: boom",
        "fails_turn": True,
    }
    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("error", "state binding update failed: boom")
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
    assert world.route_turns.ends == [("take_back", _MESSAGE, [])]
    await world.released(session_id)


async def test_an_input_from_no_route_dropped_before_its_turn_reaches_no_route(world: SessionWorld) -> None:
    session_id = await world.opened()
    await world.turn_held(session_id, "first")
    await world.send(session_id, "second")
    await close_session(session_id, force=True)
    await world.until_event(session_id, "input.dropped")

    assert world.route_turns.ends == []
    await world.released(session_id)


async def test_an_ask_of_a_route_s_turn_pauses_the_working_sign_of_its_message_until_the_ask_ends(
    world: SessionWorld, replies: SentReplies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The question's delivery fails, so the ask is withdrawn while its turn goes on."""
    moved: list[tuple[str, str | None, str]] = []
    for name in ("question_sent", "question_answered", "question_withdrawn"):
        monkeypatch.setattr(working_signal, name, lambda run_id, asked, name=name: moved.append((name, run_id, asked)))

    async def no_channel(held: Any, turn: int) -> None:
        return None

    async def refused(prepared: Any, session_id: str) -> None:
        raise ConnectionError("the question was not delivered")

    notifications_on_the_real_redis(monkeypatch)
    monkeypatch.setattr(asks, "_answered_address", no_channel)
    monkeypatch.setattr(asks, "deliver_session_ask", refused)
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "resume"}
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await _turn_ended(world, session_id)

    (asked,) = await world.events_named(session_id, "ask")
    ask_id = asked.data["ask_id"]
    assert moved == [("question_sent", _MESSAGE, ask_id), ("question_withdrawn", _MESSAGE, ask_id)]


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
    world.route_turns.binding = _HELD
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


async def test_a_turn_another_holder_takes_up_mid_turn_is_handed_the_stored_input_and_applies_the_stored_binding(
    world: SessionWorld, replies: SentReplies
) -> None:
    async def turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        world.kind.inputs.append(turn_input)
        if len(world.kind.inputs) == 1:
            await park_until(world.kind.hold_turn)
        yield MessageFinalEvent(frame_id="f1", data=FinalMessage(text="the answer"))

    world.kind.turn = turn  # type: ignore[method-assign]
    world.route_turns.injected = ShapedInput(text="hi, with the status", unseen=list(_LINES))
    world.route_turns.binding = _HELD
    session_id = await world.opened()
    replies.session_id = session_id
    world.kind.hold_turn.clear()
    await _delivered(session_id, "hi")
    await world.until_event(session_id, "turn.started")
    await poll_until(lambda: len(world.kind.inputs) == 1)
    _, task = _HOLDERS[session_id]
    await holder_lost(session_id)
    await hold_ended(task)
    world.route_turns.injected = None
    world.route_turns.binding = None

    world.kind.attach = _attached_mid_turn  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await _turn_ended(world, session_id)

    taken_up = world.kind.inputs[1]
    assert (taken_up.text, taken_up.attachments, taken_up.unseen) == ("hi, with the status", [], [])
    row = await input_of_turn(session_id, 1)
    assert row is not None
    (final,) = await world.events_named(session_id, "message.final")
    stored = BoundInput(_HELD, ShapedInput(text="hi, with the status", unseen=list(_LINES)))
    assert world.route_turns.applied == [(stored, "the answer", row.input_id, True)]
    assert world.route_turns.ends == [("settle", _MESSAGE, [f"session-{session_id}-{final.seq}"])]
    assert len(world.route_turns.opened) == 1


async def test_a_turn_whose_hold_ends_mid_turn_applies_no_update(world: SessionWorld, replies: SentReplies) -> None:
    world.route_turns.binding = _HELD
    session_id = await world.opened()
    replies.session_id = session_id
    world.kind.hold_turn.clear()
    await _delivered(session_id, "hi")
    await poll_until(lambda: len(world.kind.inputs) == 1)
    _, task = _HOLDERS[session_id]

    await holder_lost(session_id)
    await hold_ended(task)

    assert (world.route_turns.applied, world.route_turns.ends) == ([], [])
    world.kind.hold_turn.set()


async def test_a_turn_whose_end_reads_fail_applies_no_update(
    world: SessionWorld, replies: SentReplies, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def failing(session_id: str, turn: int) -> list[LoggedEvent]:
        raise ConnectionError("the session store went away")

    monkeypatch.setattr(route_turns, "turn_finals", failing)
    world.route_turns.binding = _HELD
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await world.until_holder_failed(caplog, session_id)

    assert (world.route_turns.applied, world.route_turns.ends) == ([], [])


async def test_a_turn_stopped_before_its_kind_runs_never_reaches_it_and_its_handing_is_taken_back(
    world: SessionWorld, replies: SentReplies, monkeypatch: pytest.MonkeyPatch
) -> None:
    placing = asyncio.Event()
    released = asyncio.Event()
    monkeypatch.setattr(turns, "resolve_attachments", call_held_between(placing, released, turns.resolve_attachments))
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await wait_reached(placing, "the turn's files")

    await stop_session(session_id)
    await until_commands_done(world, session_id, "stop")
    released.set()
    await _turn_ended(world, session_id)

    assert world.kind.inputs == []
    (ended,) = await world.events_named(session_id, "turn.ended")
    assert ended.data["stopped"] is True
    assert await world.events_named(session_id, "message.final") == []
    assert replies.sent == []
    assert world.route_turns.taken_back == [_MESSAGE]
    (opened,) = world.route_turns.opened
    assert opened.handed is True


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
        world.route_turns.open_raises = InputBindingError("state binding injection failed: boom")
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

    async def placed_past_the_loss(held: Any, number: int, body: ShapedInput, *_: Any) -> ResolvedInput:
        placing.set()
        await park_until(released)
        raise LookupError("the lost holder's files were never placed")

    monkeypatch.setattr(turns, "resolve_attachments", placed_past_the_loss)
    world.route_turns.binding = _HELD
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

    async def handed_past_the_loss(*args: Any) -> None:
        await hand(*args)
        handed.set()
        await park_until(released)

    monkeypatch.setattr(turns, "hand_route_turn", handed_past_the_loss)
    world.route_turns.binding = _HELD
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
    world.route_turns.binding = None
    await _delivered(session_id, "again", "m-2")
    await until_commands_done(world, session_id, "input", count=2)

    first_end, second_end = await world.events_named(session_id, "turn.ended")
    assert first_end.data["cause"] == "worker lost"
    assert second_end.data.get("cause") is None
    assert [turn.handed for turn in world.route_turns.opened if turn.opening.message_id == _MESSAGE] == [True]
    assert [end for end in world.route_turns.ends if end[1] == _MESSAGE] == [
        ("settle", _MESSAGE, []),
        ("take_back", _MESSAGE, []),
    ]
    assert [handed_input.text for handed_input in world.kind.inputs] == ["again"]


async def _record_waiting(session_id: str) -> None:
    """The session's record reads ``waiting``, as a turn with a pending ask leaves it."""
    async with skeleton_transaction() as conn:
        await conn.execute("UPDATE sessions SET state = 'waiting' WHERE id = %s", (session_id,))


async def test_a_waiting_turn_a_take_over_ends_worker_lost_settles_then_takes_back_and_the_next_message_is_handed(
    world: SessionWorld, replies: SentReplies
) -> None:
    world.route_turns.binding = _HELD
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
    world.route_turns.binding = None
    await _delivered(session_id, "again", "m-2")
    await until_commands_done(world, session_id, "input", count=2)

    first_end, second_end = await world.events_named(session_id, "turn.ended")
    assert first_end.data["cause"] == "worker lost"
    assert second_end.data.get("cause") is None
    assert [end for end in world.route_turns.ends if end[1] == _MESSAGE] == [
        ("settle", _MESSAGE, []),
        ("take_back", _MESSAGE, []),
    ]
    second = world.route_turns.opened[-1]
    assert (second.opening.message_id, second.handed) == ("m-2", True)
