"""A run's face of a session on a REAL Postgres and Redis: ``session_input``, ``session_wait``,
``interaction_answer``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.agent_kinds import EngineState, MessageDeltaEvent, MessageText
from tai42_contract.app import tai42_app
from tai42_contract.interactions import AnswerFormat
from tai42_contract.manifest import ApiToolsConfig
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateContext
from tai42_kit.backend.schedule_fire import SCHEDULE_DOOR
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app.build import build_app
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.interactions.ask.prepared import AskDraft
from tai42_skeleton.interactions.asker_context import session_asker
from tai42_skeleton.interactions.session_ask import SESSION_ANSWER_TOOL
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.registry import OperationRegistry
from tai42_skeleton.operations.sessions import send_session_input, turn_wait
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.runs.chokepoint import resume_origin
from tai42_skeleton.sessions import event_wait
from tai42_skeleton.sessions.answer_continuation import session_answer
from tai42_skeleton.sessions.inputs import read_input
from tai42_skeleton.sessions.lifecycle import register_session_answer_tool

from .._deployment_settings import set_public_base_url
from .._fakes.projected_tools import projected_operation_tools
from ..connectors.conftest import install, make_form_stdio_descriptor
from .conftest import (
    SESSIONS_DOOR,
    SessionWorld,
    asks_stored,
    attached_frames,
    failing_after_its_write,
    holder_lost,
    notifications_on_the_real_redis,
    taken_by_the_next_holder,
)

# The builtin modules register at import, as a deployment's start imports them: under the process app before it starts.
with tai42_app.bound(build_app()):
    from tai42_skeleton.tools.builtin import connections, interactions, sessions

pytestmark = pytest.mark.integration


@pytest.fixture
async def asks_world(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SessionWorld]:
    """The world with the interactions store on the live Redis and the ``session_answer`` continuation registered."""
    notifications_on_the_real_redis(monkeypatch)
    await register_session_answer_tool()
    yield world
    tai42_app.tools.remove_tool(SESSION_ANSWER_TOOL)


@pytest.fixture
def tools() -> Any:
    """The input route's operation projected as its tool face, and the builtin session and interactions tools."""
    surface = OperationRegistry()
    surface.register(operation_metadata_of(send_session_input))

    class _Tools:
        session_input = staticmethod(projected_operation_tools(surface, ApiToolsConfig())["session_input"])
        session_wait = staticmethod(sessions.session_wait)
        interaction_answer = staticmethod(interactions.interaction_answer)

    return _Tools


def _run_context(door: str) -> StateContext:
    return StateContext(door=door, candidates=None, thread=None)


@pytest.mark.parametrize("door", [API_TOOLS_DOOR.name, SCHEDULE_DOOR.name], ids=["api-tools", "schedule"])
async def test_session_input_records_the_calling_run_s_door(world: SessionWorld, tools: Any, door: str) -> None:
    session_id = await world.opened()
    with state_context(_run_context(door)):
        accepted = await tools.session_input(session_id=session_id, text="hi")
    assert accepted["turn"] == 1
    assert (await read_input(accepted["input_id"])).door == door
    await world.until_event(session_id, "turn.ended")


async def test_an_input_whose_step_after_its_write_fails_is_answered_accepted_by_the_tool_and_runs_once(
    world: SessionWorld, tools: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    failure = failing_after_its_write(monkeypatch)

    with state_context(SESSIONS_DOOR):
        accepted = await tools.session_input(session_id=session_id, text="hi")

    assert accepted["turn"] is None
    await world.until_event(session_id, "turn.ended")
    assert [event.data["input_id"] for event in await world.events_named(session_id, "input.received")] == [
        accepted["input_id"]
    ]
    assert any(entry.exc_info and entry.exc_info[1] is failure for entry in caplog.records)


async def test_the_read_answers_the_ended_turn_with_its_final_and_its_usage(world: SessionWorld, tools: Any) -> None:
    session_id = await world.opened()
    with state_context(SESSIONS_DOOR):
        accepted = await tools.session_input(session_id=session_id, text="hi")
    ended = await tools.session_wait(session_id, accepted["input_id"])
    assert ended == {
        "turn": 1,
        "stopped": False,
        "message": "echo: hi",
        "usage": {"input_tokens": 3, "output_tokens": 5, "cost_usd": 0.25},
    }


async def test_a_read_of_a_queued_input_waits_for_its_turn_and_answers_its_end(world: SessionWorld, tools: Any) -> None:
    session_id = await world.opened()
    await world.turn_held(session_id, "first")
    with state_context(SESSIONS_DOOR):
        queued = await tools.session_input(session_id=session_id, text="second")
    assert queued["turn"] is None
    reading = asyncio.create_task(tools.session_wait(session_id, queued["input_id"]))
    await asyncio.sleep(0.5)
    assert not reading.done()
    world.kind.hold_turn.set()
    ended = await asyncio.wait_for(reading, WAIT_TIMEOUT_S)
    assert (ended["turn"], ended["message"]) == (2, "echo: second")


async def test_the_read_hands_the_turn_s_ask_and_an_answer_through_the_tool_lets_the_turn_end(
    asks_world: SessionWorld, tools: Any
) -> None:
    world = asks_world
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "resume"}
    session_id = await world.opened()
    with state_context(SESSIONS_DOOR):
        accepted = await tools.session_input(session_id=session_id, text="deploy")
    waiting = await tools.session_wait(session_id, accepted["input_id"])
    assert waiting["turn"] == 1
    ask = waiting["ask"]
    assert (ask["question"], ask["answer_format"]) == ("go on?", "confirm")
    (asked,) = await world.events_named(session_id, "ask")
    assert ask["interaction_id"] == asked.data["ask_id"]

    answered = await tools.interaction_answer(ask["interaction_id"], True)
    assert answered == {"interaction_id": ask["interaction_id"], "status": "answered"}
    with pytest.raises(ToolError, match=r"^Interaction already answered$"):
        await tools.interaction_answer(ask["interaction_id"], False)
    world.kind.hold_turn.set()
    ended = await tools.session_wait(session_id, accepted["input_id"])
    assert (ended["turn"], ended["stopped"]) == (1, False)


async def _ask_raised_to_a_waiting_read(
    world: SessionWorld, tools: Any, monkeypatch: pytest.MonkeyPatch, persisted_by: Callable[[AskDraft], Awaitable[Any]]
) -> tuple[str, asyncio.Task[dict[str, Any]], asyncio.Task[str]]:
    """A session whose turn raises the kind's ask, its persist ``persisted_by``, once a read waits on the stream.

    The session, the read and the raise.
    """
    monkeypatch.setattr(AskDraft, "persist", persisted_by)
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    input_id = (await world.events_named(session_id, "turn.started"))[0].data["input_id"]
    counted = _Counted(monkeypatch)
    reading = asyncio.create_task(tools.session_wait(session_id, input_id))
    await poll_until(lambda: counted.wakes >= 1)
    raising = asyncio.create_task(
        world.runtime.ask("go on?", AnswerFormat.CONFIRM, on_expiry="resume", frame_id="f-ask")
    )
    return session_id, reading, raising


async def test_an_ask_raised_while_a_read_waits_is_handed_as_its_record_stands(
    asks_world: SessionWorld, tools: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    block_seconds = 40
    monkeypatch.setenv("TAI_SESSIONS_STREAM_BLOCK_SECONDS", str(block_seconds))
    reset_all_settings()
    persist = AskDraft.persist

    async def persisted_late(draft: AskDraft) -> Any:
        await asyncio.sleep(0.2)
        return await persist(draft)

    _, reading, raising = await _ask_raised_to_a_waiting_read(world, tools, monkeypatch, persisted_late)
    ask_id = await asyncio.wait_for(raising, WAIT_TIMEOUT_S)
    waiting = await asyncio.wait_for(reading, block_seconds / 10)
    assert waiting["ask"]["interaction_id"] == ask_id
    world.kind.hold_turn.set()


async def test_an_ask_whose_holder_is_lost_as_its_record_stands_is_handed_and_answered(
    asks_world: SessionWorld, tools: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    persist = AskDraft.persist
    stored = asyncio.Event()

    async def persisted_then_lost(draft: AskDraft) -> Any:
        await persist(draft)
        stored.set()
        await asyncio.Event().wait()

    session_id, reading, raising = await _ask_raised_to_a_waiting_read(world, tools, monkeypatch, persisted_then_lost)
    await asyncio.wait_for(stored.wait(), WAIT_TIMEOUT_S)
    raising.cancel()
    await holder_lost(session_id)

    waiting = await asyncio.wait_for(reading, WAIT_TIMEOUT_S)
    (asked,) = await world.events_named(session_id, "ask")
    assert waiting["ask"]["interaction_id"] == asked.data["ask_id"]
    assert [frame["seq"] for frame in await attached_frames(session_id) if frame["event"] == "ask"] == [asked.seq]

    async def attach(rt: Any, acknowledged: Any) -> EngineState:
        return "mid_turn"

    monkeypatch.setattr(world.kind, "attach", attach)
    await taken_by_the_next_holder(session_id)
    await tools.interaction_answer(asked.data["ask_id"], True)
    await world.until_event(session_id, "ask.answered")
    assert await world.events_named(session_id, "ask.withdrawn") == []


async def test_the_owner_s_stop_ends_the_read_stopped_with_no_cause(world: SessionWorld, tools: Any) -> None:
    from tai42_skeleton.operations.sessions import stop_session

    session_id = await world.opened()
    world.kind.hold_turn.clear()
    with state_context(SESSIONS_DOOR):
        accepted = await tools.session_input(session_id=session_id, text="long")
    reading = asyncio.create_task(tools.session_wait(session_id, accepted["input_id"]))
    await world.until_event(session_id, "turn.started")
    await stop_session(session_id)
    ended = await asyncio.wait_for(reading, WAIT_TIMEOUT_S)
    assert ended["stopped"] is True
    assert "cause" not in ended


async def test_a_dropped_input_is_refused_with_its_cause(world: SessionWorld, tools: Any) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    world.kind.start_raises = "engine down"
    with state_context(SESSIONS_DOOR):
        accepted = await deliver_input(session_id, SessionInput(text="hi"))
    (dropped,) = await world.until_event(session_id, "input.dropped")
    with pytest.raises(ToolError) as refused:
        await tools.session_wait(session_id, accepted["input_id"])
    assert str(refused.value) == f"input {accepted['input_id']} was dropped: {dropped.data['cause']}"


async def test_the_read_past_its_bound_refuses_and_the_input_runs_on(
    world: SessionWorld, tools: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_INPUT_WAIT_MAX_SECONDS", "1")
    reset_all_settings()
    session_id = await world.opened()
    await world.turn_held(session_id, "first")
    input_id = (await world.events_named(session_id, "turn.started"))[0].data["input_id"]
    with pytest.raises(ToolError) as refused:
        await tools.session_wait(session_id, input_id)
    assert str(refused.value) == f"the turn did not end within 1 seconds; input {input_id} is running"
    world.kind.hold_turn.set()
    await world.until_event(session_id, "turn.ended")


async def test_an_input_of_another_session_or_none_is_not_yours(world: SessionWorld, tools: Any) -> None:
    first = await world.opened()
    second = await world.opened()
    with state_context(SESSIONS_DOOR):
        accepted = await tools.session_input(session_id=first, text="hi")
    for session_id, input_id in ((second, accepted["input_id"]), (first, str(uuid.uuid4()))):
        with pytest.raises(ToolError) as refused:
            await tools.session_wait(session_id, input_id)
        assert str(refused.value) == f"input {input_id} is not yours or does not exist"


async def test_a_session_cannot_wait_on_its_own_turn(world: SessionWorld, tools: Any) -> None:
    session_id = await world.opened()

    class _Inside:
        owner = "deployment"

        def __init__(self, session: str) -> None:
            self.session_id = session

        async def answered_conversation(self) -> None:
            return None

        async def ask(self, *_: Any, **__: Any) -> Any:
            raise AssertionError("the read asks nothing")

    with session_asker(_Inside(session_id)), pytest.raises(ToolError, match=r"^a session cannot wait on its own turn$"):
        await tools.session_wait(session_id, str(uuid.uuid4()))


async def test_a_connection_request_s_ask_is_waited_through_and_its_answer_is_the_tool_s(
    asks_world: SessionWorld, tools: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    set_public_base_url(monkeypatch, "https://deploy.example")
    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["connection_request"]')
    monkeypatch.setenv("TAI_SESSIONS_INPUT_WAIT_MAX_SECONDS", "1")
    reset_all_settings()
    tai42_app.tools.tool(force=True)(connections.connection_request)
    install(make_form_stdio_descriptor(connector_id="acme"))
    try:
        world.kind.bridge_calls = [("c1", "connection_request", {"connector_id": "acme"})]
        session_id = await world.opened()
        world.kind.hold_turn.clear()
        with state_context(SESSIONS_DOOR):
            accepted = await tools.session_input(session_id=session_id, text="connect")
        (asked,) = await world.until_event(session_id, "ask")
        ask_id = asked.data["ask_id"]
        assert asked.data["answer_format"] == "external"
        assert asked.data["question"] == "Connect Acme"
        assert asked.data["url"] == f"https://deploy.example/connectors/acme?connect=1&ask={ask_id}"
        with pytest.raises(ToolError, match=f"^the turn did not end within 1 seconds; input {accepted['input_id']}"):
            await tools.session_wait(session_id, accepted["input_id"])

        context = StateContext(door="continuation", candidates=None, thread=session_id, run=None)
        with state_context(context), resume_origin(ask_id):
            answer = {"answer": {"connection_id": "conn-9"}, "reply_to": None, "params": None}
            await session_answer(ask_id, answer, "system:external-callback")

        async def returned() -> bool:
            return bool(world.kind.bridge_results)

        await poll_until(returned)
        (result,) = world.kind.bridge_results
        assert (result.ok, result.result) == (True, {"connection_id": "conn-9"})
        world.kind.hold_turn.set()
        await world.until_event(session_id, "turn.ended")
    finally:
        registry.reset_registry()
        tai42_app.tools.remove_tool("connection_request")


class _Counted:
    """The reads the run's read of a turn makes, counted: log reads, interactions record reads, stream wakes, and the
    wakes that brought live-only entries alone."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.log_reads = 0
        self.record_reads = 0
        self.wakes = 0
        self.delta_wakes = 0
        read_log, read_stream = turn_wait.read_input_events_after, event_wait.read_stream
        get_state = InteractionStore.get_state

        async def counted_log(*args: Any, **kwargs: Any) -> Any:
            self.log_reads += 1
            return await read_log(*args, **kwargs)

        async def counted_stream(*args: Any, **kwargs: Any) -> Any:
            self.wakes += 1
            entries = await read_stream(*args, **kwargs)
            if entries and all(fields.get("delta") for _, fields in entries):
                self.delta_wakes += 1
            return entries

        async def counted_state(store: InteractionStore, *args: Any, **kwargs: Any) -> Any:
            self.record_reads += 1
            return await get_state(store, *args, **kwargs)

        monkeypatch.setattr(turn_wait, "read_input_events_after", counted_log)
        monkeypatch.setattr(event_wait, "read_stream", counted_stream)
        monkeypatch.setattr(InteractionStore, "get_state", counted_state)

    def taken(self) -> tuple[int, int, int]:
        """The counts so far, then zeroed."""
        counts = (self.log_reads, self.record_reads, self.wakes)
        self.log_reads = self.record_reads = self.wakes = self.delta_wakes = 0
        return counts


async def test_the_read_costs_a_log_read_per_wake_and_a_record_read_per_open_ask_and_the_answer_reads_no_log(
    asks_world: SessionWorld, tools: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "resume"}
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    await asks_stored(world, session_id)
    counted = _Counted(monkeypatch)
    input_id = (await world.events_named(session_id, "turn.started"))[0].data["input_id"]

    ask = (await tools.session_wait(session_id, input_id))["ask"]
    log_reads, record_reads, wakes = counted.taken()
    # No wake: the input's own events up to its turn's start, then the turn's; the one open ask's record.
    assert (log_reads, record_reads, wakes) == (2, 1, 0)

    await tools.interaction_answer(ask["interaction_id"], True)
    log_reads, record_reads, wakes = counted.taken()
    # The answer door's own read of the ask's record before its write, and no read of the session's log.
    assert (log_reads, record_reads, wakes) == (0, 1, 0)

    world.kind.hold_turn.set()
    ended = await tools.session_wait(session_id, input_id)
    log_reads, record_reads, wakes = counted.taken()
    assert ended["stopped"] is False
    # The two reads to the turn's start, then one log read per wake past the last ``seq`` read; one record read of the
    # answered ask while the log has not ended it, none once it has.
    assert record_reads <= wakes + 1
    assert log_reads == wakes + 2


async def test_a_wake_that_brings_deltas_alone_reads_no_log_and_no_record(
    world: SessionWorld, tools: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    deltas = 5
    own_turn = world.kind.turn

    async def streaming_turn(rt: Any, turn_input: Any) -> AsyncIterator[Any]:
        async for event in own_turn(rt, turn_input):
            if event.event == "message.final":
                for n in range(deltas):
                    yield MessageDeltaEvent(frame_id=f"fd{n}", data=MessageText(text=f"part {n}"))
                    await asyncio.sleep(0.05)
            yield event

    monkeypatch.setattr(world.kind, "turn", streaming_turn)
    session_id = await world.opened()
    await world.turn_held(session_id, "stream")
    input_id = (await world.events_named(session_id, "turn.started"))[0].data["input_id"]
    counted = _Counted(monkeypatch)
    reading = asyncio.create_task(tools.session_wait(session_id, input_id))
    await poll_until(lambda: counted.wakes >= 1)  # the read waits on the turn's stream
    world.kind.hold_turn.set()
    ended = await asyncio.wait_for(reading, WAIT_TIMEOUT_S)
    assert ended["message"] == "echo: stream"
    delta_wakes = counted.delta_wakes
    log_reads, record_reads, wakes = counted.taken()
    # The two reads to the turn's start, then one log read per wake that brought a logged event or nothing.
    assert delta_wakes >= 1
    assert (log_reads, record_reads) == (2 + wakes - delta_wakes, 0)
