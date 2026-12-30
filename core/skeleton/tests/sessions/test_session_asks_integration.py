"""A session's asks on a REAL Postgres and Redis: the raise, the ``answer`` command, the expiry, the cancel,
the stop.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    Acknowledged,
    AskAnswered,
    AskExpired,
    AskWithdrawn,
    BackgroundFinishedEvent,
    BridgeCallResult,
    EngineState,
    FinalMessage,
    MessageFinalEvent,
    RuntimeRefused,
    SessionRuntime,
    WorkFinished,
)
from tai42_contract.app import tai42_app
from tai42_contract.interactions import AnswerFormat, AskAnswer, ParkResumeUnauthorizedError
from tai42_contract.states import StateContext
from tai42_contract.tools import RetryLevel
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.interactions import continuation_frame
from tai42_skeleton.interactions.continuation_dispatch import EXPIRY_ANSWERED_BY
from tai42_skeleton.interactions.session_ask import SESSION_ANSWER_TOOL, deliver_session_ask
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.interactions import answer_interaction, cancel_interaction
from tai42_skeleton.operations.sessions import stop_session
from tai42_skeleton.runs.chokepoint import resume_origin
from tai42_skeleton.sessions.actor import asks
from tai42_skeleton.sessions.actor.asks import OPEN_WORK_KILL_REFUSAL
from tai42_skeleton.sessions.actor.opening import logged_acknowledgement
from tai42_skeleton.sessions.answer_continuation import session_answer
from tai42_skeleton.sessions.lifecycle import register_session_answer_tool

from .conftest import (
    ENGINE_ORIGIN,
    OWN_KEY_DISABLED,
    SessionWorld,
    asks_stored,
    call_held_between,
    command_payloads,
    commands_taken_and_done,
    holder_lost,
    notifications_on_the_real_redis,
    taken_by_the_next_holder,
    until_commands_done,
)

pytestmark = pytest.mark.integration

_ASKS = "ask_probe_asks"
_CALLS_ASKS = "ask_probe_calls_asks"


@pytest.fixture
async def asks_world(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SessionWorld]:
    """The world with the interactions store on the live Redis and the ``session_answer`` continuation registered."""
    notifications_on_the_real_redis(monkeypatch)
    await register_session_answer_tool()
    yield world
    tai42_app.tools.remove_tool(SESSION_ANSWER_TOOL)


async def _end_fired(session_id: str, ask_id: str, answered_by: str, answer: Any = None) -> None:
    """Run the ask's ``session_answer`` continuation as the machinery runs it: in the context the ask was raised in."""
    context = StateContext(door="continuation", candidates=None, thread=session_id, run=None)
    with state_context(context), resume_origin(ask_id):
        await session_answer(ask_id, {"answer": answer, "reply_to": None, "params": None}, answered_by)


async def test_the_kind_s_ask_is_logged_waiting_and_its_answer_reaches_the_kind(asks_world: SessionWorld) -> None:
    world = asks_world
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "resume"}
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    (asked,) = await asks_stored(world, session_id)
    assert asked.frame_id is not None
    assert {key: asked.data[key] for key in ("question", "answer_format", "on_expiry")} == {
        "question": "go on?",
        "answer_format": "confirm",
        "on_expiry": "resume",
    }
    assert "call_id" not in asked.data
    assert (asked.work_id, "work_id" in asked.data) == (None, False)
    assert await world.state(session_id) == "waiting"
    ask_id = asked.data["ask_id"]

    await answer_interaction(ask_id, True)

    (end,) = await world.until_event(session_id, "ask.answered")
    assert end.data["ask_id"] == ask_id
    assert end.data["by"]
    assert not end.data["by"].startswith("system:")

    async def handed() -> bool:
        return bool(world.kind.answers)

    await poll_until(handed)
    ((handed_id, outcome),) = world.kind.answers
    assert handed_id == ask_id
    assert isinstance(outcome, AskAnswered)
    assert outcome.answer.answer is True
    assert await world.state(session_id) == "running"
    await until_commands_done(world, session_id, "answer")
    assert await command_payloads(session_id, "answer") == [{"ask_id": ask_id, "answered_by": end.data["by"]}]
    world.kind.hold_turn.set()
    await world.until_event(session_id, "turn.ended")


async def test_a_redelivered_end_writes_one_answer_command(asks_world: SessionWorld) -> None:
    world = asks_world
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "text", "on_expiry": "resume"}
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    (asked,) = await asks_stored(world, session_id)
    ask_id = asked.data["ask_id"]

    await _end_fired(session_id, ask_id, "alice", "yes")
    await _end_fired(session_id, ask_id, "alice", "yes")

    await until_commands_done(world, session_id, "answer")
    assert await command_payloads(session_id, "answer") == [{"ask_id": ask_id, "answered_by": "alice"}]
    world.kind.hold_turn.set()


async def test_only_the_platform_s_own_drive_of_the_ask_puts_its_answer_on_the_queue(
    asks_world: SessionWorld,
) -> None:
    world = asks_world
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "text", "on_expiry": "resume"}
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    (asked,) = await asks_stored(world, session_id)
    answer = {"answer": "yes", "reply_to": None, "params": None}

    with state_context(StateContext(door="continuation", candidates=None, thread=session_id, run=None)):
        with pytest.raises(ParkResumeUnauthorizedError):
            await session_answer(asked.data["ask_id"], answer, "alice")
        with resume_origin("another-ask"), pytest.raises(ParkResumeUnauthorizedError):
            await session_answer(asked.data["ask_id"], answer, "alice")

    assert await command_payloads(session_id, "answer") == []
    world.kind.hold_turn.set()


async def test_the_answer_reaches_a_session_whose_key_is_refused_at_the_answer(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "text", "on_expiry": "resume"}
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    (asked,) = await asks_stored(world, session_id)

    def refused(*_args: Any, **_named: Any) -> Any:
        raise IdentityBindError(door="continuation", cause=OWN_KEY_DISABLED)

    monkeypatch.setattr(continuation_frame, "bind_execution_identity", refused)
    await answer_interaction(asked.data["ask_id"], "yes")

    (end,) = await world.until_event(session_id, "ask.answered")
    assert end.data["ask_id"] == asked.data["ask_id"]
    world.kind.hold_turn.set()


async def test_a_person_s_answer_equal_to_a_marker_is_an_answer(asks_world: SessionWorld) -> None:
    world = asks_world
    world.kind.ask_in_turn = {"question": "status?", "answer_format": "text", "on_expiry": "resume"}
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    (asked,) = await asks_stored(world, session_id)

    await _end_fired(session_id, asked.data["ask_id"], "alice", "withdrawn")

    (end,) = await world.until_event(session_id, "ask.answered")
    assert end.data["by"] == "alice"
    world.kind.hold_turn.set()


async def test_an_expiry_with_resume_hands_the_kind_expired(asks_world: SessionWorld) -> None:
    world = asks_world
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "resume"}
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    (asked,) = await asks_stored(world, session_id)
    ask_id = asked.data["ask_id"]

    await _end_fired(session_id, ask_id, EXPIRY_ANSWERED_BY, "__expired__")

    (end,) = await world.until_event(session_id, "ask.expired")
    assert end.data == {"ask_id": ask_id, "on_expiry": "resume"}

    async def handed() -> bool:
        return bool(world.kind.answers)

    await poll_until(handed)
    assert world.kind.answers == [(ask_id, AskExpired())]
    world.kind.hold_turn.set()


async def test_an_expiry_with_kill_stops_the_turn_and_withdraws_its_other_asks(asks_world: SessionWorld) -> None:
    world = asks_world
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "kill"}
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    (asked,) = await asks_stored(world, session_id)
    second = await world.runtime.ask("and then?", AnswerFormat.TEXT, on_expiry="resume", frame_id="f-second")

    await _end_fired(session_id, asked.data["ask_id"], EXPIRY_ANSWERED_BY)

    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data["stopped"] is True
    assert ended.data["cause"] == "ask expired"
    (withdrawn,) = await world.events_named(session_id, "ask.withdrawn")
    assert withdrawn.data == {"ask_id": second, "cause": "stopped"}
    assert "interrupt" in world.kind.calls
    assert world.kind.answers == []
    await until_commands_done(world, session_id, "withdraw")
    with pytest.raises(ConflictError, match=f"ask {second} was withdrawn \\(stopped\\)"):
        await answer_interaction(second, "late")


async def test_a_person_s_cancel_withdraws_the_ask_and_hands_the_kind_the_withdrawal(asks_world: SessionWorld) -> None:
    world = asks_world
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "resume"}
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    (asked,) = await asks_stored(world, session_id)
    ask_id = asked.data["ask_id"]

    assert (await cancel_interaction(ask_id))["status"] == "cancelled"

    (withdrawn,) = await world.until_event(session_id, "ask.withdrawn")
    assert withdrawn.data == {"ask_id": ask_id, "cause": "cancelled"}

    async def handed() -> bool:
        return bool(world.kind.answers)

    await poll_until(handed)
    assert world.kind.answers == [(ask_id, AskWithdrawn(cause="cancelled"))]
    with pytest.raises(ConflictError, match=f"ask {ask_id} was withdrawn \\(cancelled\\)"):
        await answer_interaction(ask_id, True)
    world.kind.hold_turn.set()


async def test_a_stop_withdraws_the_turn_s_pending_asks(asks_world: SessionWorld) -> None:
    world = asks_world
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "resume"}
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    (asked,) = await asks_stored(world, session_id)

    await stop_session(session_id)

    (withdrawn,) = await world.until_event(session_id, "ask.withdrawn")
    assert withdrawn.data == {"ask_id": asked.data["ask_id"], "cause": "stopped"}
    await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "withdraw")
    with pytest.raises(ConflictError, match="was withdrawn \\(stopped\\)"):
        await answer_interaction(asked.data["ask_id"], True)


async def test_an_ask_of_open_work_with_kill_is_refused(asks_world: SessionWorld) -> None:
    world = asks_world
    world.kind.start_work = "w1"
    session_id = await world.opened()
    await world.send(session_id, "work")
    await world.until_event(session_id, "background.started")
    await world.idle(session_id)

    with pytest.raises(RuntimeRefused, match=OPEN_WORK_KILL_REFUSAL):
        await world.runtime.work("w1").ask("go on?", AnswerFormat.CONFIRM, on_expiry="kill", frame_id="fw")

    ask_id = await world.runtime.work("w1").ask("go on?", AnswerFormat.CONFIRM, on_expiry="resume", frame_id="fw")
    (asked,) = await asks_stored(world, session_id)
    assert asked.data["ask_id"] == ask_id
    assert (asked.work_id, "work_id" in asked.data) == ("w1", False)
    assert await world.state(session_id) == "idle"


async def test_an_ask_of_open_work_its_acknowledgement_and_its_end_carry_the_work_s_id(
    asks_world: SessionWorld,
) -> None:
    world = asks_world
    world.kind.start_work = "w1"
    session_id = await world.opened()
    await world.send(session_id, "work")
    await world.until_work_open(session_id, "w1")
    ask_id = await world.runtime.work("w1").ask("go on?", AnswerFormat.CONFIRM, on_expiry="resume", frame_id="fw")
    await asks_stored(world, session_id)

    (acknowledged,) = (await logged_acknowledgement(session_id)).asks
    assert (acknowledged.ask_id, acknowledged.turn, acknowledged.work_id) == (ask_id, 1, "w1")

    finished = BackgroundFinishedEvent(frame_id="fw-end", data=WorkFinished(work_id="w1", ok=True, result="done"))
    await world.runtime.work("w1").emit(finished)

    (withdrawn,) = await world.until_event(session_id, "ask.withdrawn")
    assert (withdrawn.turn, withdrawn.work_id, withdrawn.data) == (
        1,
        "w1",
        {"ask_id": ask_id, "cause": "work ended"},
    )


@pytest.mark.parametrize("frame", ["ask", "ask logged first", "engine turn"])
async def test_a_take_over_acknowledges_a_works_event_written_beside_an_earlier_frame_s_act(
    asks_world: SessionWorld, frame: str
) -> None:
    world = asks_world
    world.kind.start_work = "w1"
    session_id = await world.opened(keep_running=True)
    await world.send(session_id, "work")
    await world.until_event(session_id, "turn.ended")
    rt = world.runtime
    act = (
        rt.open_turn(ENGINE_ORIGIN, "life/3")
        if frame == "engine turn"
        else rt.work("w1").ask("go on?", AnswerFormat.CONFIRM, on_expiry="resume", frame_id="life/3")
    )
    # Begun as a kind begins an act beside its reading, before it reads the next frame.
    beside = asyncio.Task(act, loop=asyncio.get_running_loop(), eager_start=True)
    if frame == "ask logged first":
        await beside
    await rt.work("w1").emit(MessageFinalEvent(frame_id="life/4", data=FinalMessage(text="done")))
    await beside
    rows = [event.frame_id for event in await world.events(session_id) if (event.frame_id or "").startswith("life/")]
    assert rows == (["life/3", "life/4"] if frame == "ask logged first" else ["life/4", "life/3"])
    await holder_lost(session_id)
    attached: asyncio.Future[Acknowledged] = asyncio.get_running_loop().create_future()

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        attached.set_result(acknowledged)
        return "idle"

    world.kind.attach = attach  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)

    acknowledged = await asyncio.wait_for(attached, WAIT_TIMEOUT_S)
    assert acknowledged.frame_id == "life/4"
    if frame == "engine turn":
        assert acknowledged.turn is not None
        assert (acknowledged.turn.frame_id, acknowledged.asks) == ("life/3", [])
    else:
        assert (acknowledged.turn, [ask.frame_id for ask in acknowledged.asks]) == (None, ["life/3"])


async def test_an_answer_taken_by_a_lost_holder_is_handed_again_and_acknowledged(asks_world: SessionWorld) -> None:
    world = asks_world
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "resume"}
    session_id = await world.opened(keep_running=True)
    await world.turn_held(session_id, "deploy")
    (asked,) = await asks_stored(world, session_id)
    ask_id = asked.data["ask_id"]
    handed = asyncio.Event()

    async def lost_before_the_hand_off(rt: Any, handed_id: str, outcome: Any) -> None:
        handed.set()
        await asyncio.Event().wait()

    world.kind.answer = lost_before_the_hand_off  # type: ignore[method-assign]
    await _end_fired(session_id, ask_id, "alice", True)
    await asyncio.wait_for(handed.wait(), WAIT_TIMEOUT_S)
    await world.until_event(session_id, "ask.answered")

    acknowledged = await logged_acknowledgement(session_id)
    assert [ask.ask_id for ask in acknowledged.asks] == [ask_id]

    del world.kind.answer
    await holder_lost(session_id)
    assert await commands_taken_and_done(session_id, "answer") == [(True, False)]
    assert await command_payloads(session_id, "answer") == [
        {"ask_id": ask_id, "answer": {"answer": True, "reply_to": None, "params": None}, "answered_by": "alice"}
    ]
    await taken_by_the_next_holder(session_id)

    async def handed_again() -> bool:
        return any(handed_id == ask_id for handed_id, _ in world.kind.answers)

    await poll_until(handed_again)
    assert len(await world.events_named(session_id, "ask.answered")) == 1
    await until_commands_done(world, session_id, "answer")
    assert await command_payloads(session_id, "answer") == [{"ask_id": ask_id, "answered_by": "alice"}]


def _answer_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register ``ask_probe_asks``, which asks the session's owner its question and returns the answer, in reach."""

    @tai42_app.tools.tool(force=True)
    async def ask_probe_asks(question: str) -> Any:
        """Ask the session's owner ``question`` and return the answer."""
        answered = await tai42_app.interactions.ask(question, mode="async", to="caller")
        assert isinstance(answered, AskAnswer)
        return answered.answer

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["ask_probe_*"]')
    reset_all_settings()
    notifications_on_the_real_redis(monkeypatch)


async def test_a_bridge_call_s_ask_waits_for_its_answer(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    _answer_probe(monkeypatch)
    try:
        world.kind.bridge_calls = [("c1", _ASKS, {"question": "which one?"})]
        session_id = await world.opened()
        await world.turn_held(session_id, "pick")
        (asked,) = await asks_stored(world, session_id)
        assert asked.data["call_id"] == "c1"
        assert asked.frame_id is None

        await answer_interaction(asked.data["ask_id"], "the blue one")

        async def returned() -> bool:
            return bool(world.kind.bridge_results)

        await poll_until(returned)
        (result,) = world.kind.bridge_results
        assert result.ok is True
        assert result.result == "the blue one"
        world.kind.hold_turn.set()
    finally:
        tai42_app.tools.remove_tool(_ASKS)


async def test_a_tool_called_again_where_it_is_not_known_whether_it_ran_asks_once_when_its_question_expires(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    _answer_probe(monkeypatch)

    @tai42_app.tools.tool(force=True)
    async def ask_probe_calls_asks() -> Any:
        """Call the asking tool, once more where it is not known whether it ran."""
        return await tai42_app.tools.run_tool(_ASKS, {"question": "which one?"}, retry=RetryLevel.NOT_KNOWN)

    try:
        world.kind.bridge_calls = [("c1", _CALLS_ASKS, {})]
        session_id = await world.opened()
        await world.turn_held(session_id, "pick")
        (asked,) = await asks_stored(world, session_id)

        await _end_fired(session_id, asked.data["ask_id"], EXPIRY_ANSWERED_BY)

        async def returned_or_asked_again() -> bool:
            return bool(world.kind.bridge_results) or len(await world.events_named(session_id, "ask")) > 1

        await poll_until(returned_or_asked_again)
        assert len(await world.events_named(session_id, "ask")) == 1
        (result,) = world.kind.bridge_results
        assert result.ok is False
        world.kind.hold_turn.set()
    finally:
        tai42_app.tools.remove_tool(_CALLS_ASKS)
        tai42_app.tools.remove_tool(_ASKS)


async def _bridge_ask_ended_while_delivering(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, end: Callable[[str], Awaitable[Any]]
) -> tuple[str, BridgeCallResult]:
    """A bridge call's ask ended by ``end`` while its delivery is held, then delivered: its id and the call's result."""
    delivering, delivered = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(asks, "deliver_session_ask", call_held_between(delivering, delivered, deliver_session_ask))
    _answer_probe(monkeypatch)
    try:
        world.kind.bridge_calls = [("c1", _ASKS, {"question": "which one?"})]
        session_id = await world.opened()
        await world.turn_held(session_id, "pick")
        await asyncio.wait_for(delivering.wait(), WAIT_TIMEOUT_S)
        (asked,) = await asks_stored(world, session_id)
        ask_id = str(asked.data["ask_id"])

        await end(ask_id)
        await until_commands_done(world, session_id, "answer")
        delivered.set()

        async def returned() -> bool:
            return bool(world.kind.bridge_results)

        await poll_until(returned)
        (result,) = world.kind.bridge_results
        world.kind.hold_turn.set()
        return ask_id, result
    finally:
        tai42_app.tools.remove_tool(_ASKS)


async def test_a_bridge_call_s_ask_answered_while_it_is_delivered_returns_the_answer(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def answered(ask_id: str) -> None:
        await answer_interaction(ask_id, "the blue one")

    _, result = await _bridge_ask_ended_while_delivering(asks_world, monkeypatch, answered)

    assert result.ok is True
    assert result.result == "the blue one"


async def test_a_bridge_call_s_ask_cancelled_while_it_is_delivered_fails_with_the_withdrawal(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cancelled(ask_id: str) -> None:
        await cancel_interaction(ask_id)

    ask_id, result = await _bridge_ask_ended_while_delivering(asks_world, monkeypatch, cancelled)

    assert result.ok is False
    assert result.error == f"ask {ask_id} was withdrawn (cancelled)"


async def test_a_bridge_call_s_ask_naming_a_channel_is_refused(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world

    @tai42_app.tools.tool(force=True)
    async def ask_probe_asks(question: str) -> Any:
        """Ask ``question`` over a channel."""
        return await tai42_app.interactions.ask(question, channel="elsewhere")

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["ask_probe_*"]')
    reset_all_settings()
    notifications_on_the_real_redis(monkeypatch)
    try:
        world.kind.bridge_calls = [("c1", _ASKS, {"question": "which one?"})]
        session_id = await world.opened()
        await world.send(session_id, "pick")
        (result_event,) = await world.until_event(session_id, "bridge.result")
        assert result_event.data["ok"] is False
        assert (
            "an ask inside a session is addressed to the session's owner through the session's door: "
            "channel is not read here"
        ) in result_event.data["error"]
    finally:
        tai42_app.tools.remove_tool(_ASKS)


async def test_a_question_a_tool_asks_after_its_call_s_turn_ended_is_refused_while_the_next_turn_runs(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    asks_now = asyncio.Event()

    @tai42_app.tools.tool(force=True)
    async def ask_probe_asks(question: str) -> Any:
        """Ask the session's owner ``question`` once the test lets it."""
        await park_until(asks_now)
        return await tai42_app.interactions.ask(question, mode="async", to="caller")

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["ask_probe_*"]')
    reset_all_settings()
    try:
        world.kind.bridge_wait = 0.2
        world.kind.bridge_calls = [("c1", _ASKS, {"question": "which one?"})]
        session_id = await world.opened()
        await world.send(session_id, "pick")
        await world.until_event(session_id, "turn.ended")
        assert world.kind.bridge_waits_ended == ["c1"]
        world.kind.bridge_calls = []
        await world.turn_held(session_id, "next", turn=2)

        asks_now.set()

        (result,) = await world.until_event(session_id, "bridge.result")
        assert (result.turn, result.data["call_id"], result.data["ok"]) == (1, "c1", False)
        assert "turn 1 ended" in result.data["error"]
        assert await world.events_named(session_id, "ask") == []
        assert await world.state(session_id) == "running"
        world.kind.hold_turn.set()
        await world.until_event(session_id, "turn.ended", count=2)
    finally:
        asks_now.set()
        tai42_app.tools.remove_tool(_ASKS)
