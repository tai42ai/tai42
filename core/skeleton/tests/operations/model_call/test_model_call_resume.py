"""The resume of a paused model call: its step driven once, at the last of its answers, by the one worker that holds
it, and a redelivered answer given the end the run already had."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import threading
from collections.abc import Awaitable, Callable, Iterator, Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from redis.exceptions import ConnectionError as RedisConnectionError
from tai42_contract.conversations import TurnSupersededError
from tai42_contract.interactions import (
    ParkRunTakenDownError,
    ResumeBuffered,
    RunFailed,
    SuspendedInteraction,
    reset_drive_redelivery,
    set_drive_redelivery,
)
from tai42_kit.interactions.park_index import DriveInProgressError, DriveLease, LeaseLostError, ParkIndex
from tai42_kit.llm import call_model, models
from tai42_kit.llm.models import chat_build
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, park_until_blocking, wait_reached

from tai42_skeleton.operations.model_call import run
from tai42_skeleton.operations.model_call.errors import ThreadDriveLostError
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause.errors import PauseBarrierNotFoundError
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.middleware import park_error_answer
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call
from tai42_skeleton.presets.secret_refs import ReferencedSecret

from ..._fakes.scripted_chat import answer, call
from ..._textless_errors import textless_errors
from ._lost_drive import cut_off, refresh_at_once
from ._rig import DURABLE, Rig, RigTool, asking_tool, drive_key, rig_bound

_STORED_NAME = stored_thread_name("alice", "t")
_THREAD_KEY = thread_key(DURABLE, _STORED_NAME)


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


async def _paused(rig: Rig, *tools: RigTool, **fields: Any) -> str:
    """A call on thread ``t`` paused on each of ``tools`` that asks; the id of its step."""
    for tool in tools:
        rig.tools.add(tool)
    asks = [tool.name for tool in tools if tool.pauses]
    rig.script(answer(tool_calls=[{"id": f"c{i}", "name": name, "args": {}} for i, name in enumerate(asks)]))
    paused = await rig.call(
        input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=[tool.name for tool in tools], **fields
    )
    assert isinstance(paused, SuspendedInteraction)
    [step] = await pause_index().live_steps(_THREAD_KEY)
    return step


async def _lapsed(rig: Rig, step: str) -> None:
    """Let the lost worker's leases of the step and of its thread lapse."""
    await rig.redis.delete(pause_index().lease_key(_THREAD_KEY, step), drive_key("t"))


async def test_a_call_and_its_resume_merge_the_models_settings_off_the_event_loop(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: list[int] = []

    def recorded(provider: str) -> Any:
        threads.append(threading.get_ident())
        return chat_build(provider)

    monkeypatch.setattr("tai42_kit.llm.call_settings.chat_build", recorded)
    await _paused(rig, asking_tool("q1"), llm_kwargs={"temperature": 0.1})
    of_the_call = len(threads)
    rig.script(answer("blue it is"))
    assert await resume_model_call("q1", "blue") == "blue it is"

    assert 0 < of_the_call < len(threads)
    assert threading.get_ident() not in threads


async def test_a_redelivered_answer_is_given_the_runs_end_and_drives_nothing(rig: Rig) -> None:
    await _paused(rig, asking_tool("q1"))
    model = rig.script(answer("blue it is"))
    assert await resume_model_call("q1", "blue") == "blue it is"

    assert await resume_model_call("q1", "green") == "blue it is"

    assert len(model.sent) == 1
    latest = rig.savers[DURABLE].get_tuple({"configurable": {"thread_id": _STORED_NAME}})
    assert latest is not None
    messages = latest.checkpoint["channel_values"]["messages"]
    assert [m.content for m in messages if isinstance(m, ToolMessage)] == ["blue"]


def _after_the_command_naming(redis: Any, name: str, act: Callable[[], Awaitable[object]]) -> None:
    """Run ``act`` whole, once, between the first command that names ``name`` and the command after it."""
    execute, acted = redis.execute_command, False

    async def _execute(*args: Any, **options: Any) -> Any:
        nonlocal acted
        reply = await execute(*args, **options)
        if name in args and not acted:
            acted = True
            await act()
        return reply

    redis.execute_command = _execute


_step_goes_after = pytest.mark.parametrize(
    "command",
    ["entry", "expected", "output:q1"],
    ids=["the-question-is-read", "the-barrier-is-read", "the-answer-is-written"],
)


def _named(command: str) -> str:
    return pause_index().entry_key("q1") if command == "entry" else command


@_step_goes_after
async def test_a_redelivered_answer_whose_step_another_drive_ends_meanwhile_is_given_the_runs_end(
    rig: Rig, command: str
) -> None:
    await _paused(rig, asking_tool("q1"))
    model = rig.script(answer("blue it is"))
    driven: list[Any] = []

    async def driven_to_its_end() -> None:
        driven.append(await asyncio.create_task(resume_model_call("q1", "blue")))

    _after_the_command_naming(rig.redis, _named(command), driven_to_its_end)

    assert await resume_model_call("q1", "blue") == "blue it is"

    assert driven == ["blue it is"]
    assert len(model.sent) == 1


@_step_goes_after
async def test_an_answer_whose_step_is_lost_with_no_end_recorded_raises(rig: Rig, command: str) -> None:
    step = await _paused(rig, asking_tool("q1"))
    model = rig.script()

    async def lost() -> None:
        await rig.redis.delete(pause_index().barrier_key(_THREAD_KEY, step))

    _after_the_command_naming(rig.redis, _named(command), lost)

    with pytest.raises(PauseBarrierNotFoundError):
        await resume_model_call("q1", "blue")

    assert model.sent == []


async def test_a_redelivered_answer_ends_failed_a_run_whose_worker_was_lost_in_its_model_request(rig: Rig) -> None:
    requested, released = threading.Event(), threading.Event()

    def hanging(_messages: Sequence[BaseMessage]) -> AIMessage:
        requested.set()
        park_until_blocking(released)
        return answer("too late")

    step = await _paused(rig, asking_tool("q1"))
    rig.script(hanging)
    lost = asyncio.create_task(resume_model_call("q1", "blue"))
    try:
        assert await asyncio.to_thread(requested.wait, WAIT_TIMEOUT_S)
        await _lapsed(rig, step)
        model = rig.script(answer("blue it is"))

        failed = await resume_model_call("q1", "blue")

        assert isinstance(failed, RunFailed)
        assert cut_off(failed.outcome)
        record = await pause_index().read_resolution(_THREAD_KEY, step)
        assert record is not None
        assert (record.resolution, record.value) == ("terminal", failed)
        assert await resume_model_call("q1", "blue") == failed
        assert model.sent == []
        assert _places(rig) == ["blue"]
    finally:
        released.set()
    with pytest.raises(LeaseLostError):
        await lost


async def test_a_redelivered_answer_ends_failed_a_run_whose_worker_was_lost_before_its_model_turns_checkpoint(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    step = await _paused(rig, asking_tool("q1"), RigTool(name="look", run=lambda: "seen"))
    saver = rig.savers[DURABLE]
    stored, reached = saver.aput, asyncio.Event()

    async def stuck_at_the_model_turn(config: Any, checkpoint: Any, metadata: Any, versions: Any) -> Any:
        if isinstance(checkpoint["channel_values"]["messages"][-1], AIMessage):
            reached.set()
            await asyncio.Event().wait()
        return await stored(config, checkpoint, metadata, versions)

    with monkeypatch.context() as patched:
        patched.setattr(saver, "aput", stuck_at_the_model_turn)
        rig.script(call("look", "c9"), answer("too late"))
        lost = asyncio.create_task(resume_model_call("q1", "blue"))
        await wait_reached(reached, "the resumed model turn's checkpoint")
    await _lapsed(rig, step)
    model = rig.script(answer("blue it is"))

    failed = await resume_model_call("q1", "blue")

    assert isinstance(failed, RunFailed)
    assert cut_off(failed.outcome)
    assert model.sent == []
    lost.cancel()
    await asyncio.gather(lost, return_exceptions=True)


async def test_an_answer_that_is_a_list_typed_as_message_blocks_reaches_the_model_as_its_json_text(rig: Rig) -> None:
    await _paused(rig, asking_tool("q1"))
    model = rig.script(answer("seen"))

    assert await resume_model_call("q1", [{"type": "file", "id": 7}]) == "seen"

    assert [m.content for m in model.sent[0] if isinstance(m, ToolMessage)] == ['[{"type": "file", "id": 7}]']


async def test_two_answers_of_one_step_drive_it_once_at_the_last(rig: Rig) -> None:
    second = RigTool(name="ask_again", run=asking_tool("q2").run, pauses=True)
    await _paused(rig, asking_tool("q1"), second)
    model = rig.script(answer("blue and round"))

    waiting = await resume_model_call("q2", "round")
    assert isinstance(waiting, ResumeBuffered)
    assert waiting.remaining_ids == ["q1"]
    assert model.sent == []
    assert await resume_model_call("q1", "blue") == "blue and round"

    assert len(model.sent) == 1
    assert [m.content for m in model.sent[0] if isinstance(m, ToolMessage)] == ["blue", "round"]


async def test_an_answer_that_meets_a_drive_of_its_step_raises_and_the_drive_ends_the_run(rig: Rig) -> None:
    started, released = asyncio.Event(), asyncio.Event()

    async def slow() -> str:
        started.set()
        await park_until(released)
        return "done"

    await _paused(rig, asking_tool("q1"), RigTool(name="slow", run=slow))
    rig.script(call("slow", "c9"), answer("ended"))
    driving = asyncio.create_task(resume_model_call("q1", "blue"))
    await wait_reached(started, "the resumed run's tool call")

    with pytest.raises(DriveInProgressError):
        await resume_model_call("q1", "blue")

    released.set()
    assert await driving == "ended"


async def test_a_drive_that_lost_its_lease_records_no_end(rig: Rig) -> None:
    async def taken_over() -> str:
        await rig.redis.set(pause_index().lease_key(_THREAD_KEY, step), "another worker")
        return "done"

    step = await _paused(rig, asking_tool("q1"), RigTool(name="slow", run=taken_over))
    rig.script(call("slow", "c9"), answer("ended"))

    with pytest.raises(LeaseLostError):
        await resume_model_call("q1", "blue")

    assert await pause_index().read_resolution(_THREAD_KEY, step) is None
    assert await pause_index().live_steps(_THREAD_KEY) == [step]
    assert await rig.redis.get(pause_index().lease_key(_THREAD_KEY, step)) == "another worker"


def _places(rig: Rig) -> list[Any]:
    """What stands in the tool calls' places of thread ``t``."""
    latest = rig.savers[DURABLE].get_tuple({"configurable": {"thread_id": _STORED_NAME}})
    assert latest is not None
    return [m.content for m in latest.checkpoint["channel_values"]["messages"] if isinstance(m, ToolMessage)]


async def test_a_failed_resume_that_lost_its_lease_writes_nothing_to_the_thread(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    step = await _paused(rig, asking_tool("q1"))
    paused = _places(rig)

    async def taken_over(*_arguments: Any) -> None:
        await rig.redis.set(pause_index().lease_key(_THREAD_KEY, step), "another worker")
        raise ConnectionError("the store is away")

    monkeypatch.setattr(run, "_driven", taken_over)
    rig.script()
    with pytest.raises(LeaseLostError):
        await resume_model_call("q1", "blue")

    assert _places(rig) == paused
    assert await pause_index().live_steps(_THREAD_KEY) == [step]


async def _resumed_into(rig: Rig, raised: BaseException) -> str:
    """A paused call whose resumed run's tool raises ``raised``, ready to be resumed; the id of its step."""

    def fails() -> None:
        raise raised

    step = await _paused(rig, asking_tool("q1"), RigTool(name="fails", run=fails))
    rig.script(call("fails", "c9"), answer("never asked for"))
    return step


async def test_a_resume_of_a_run_taken_down_records_no_end_and_leaves_the_step_to_the_kill(rig: Rig) -> None:
    step = await _resumed_into(rig, ParkRunTakenDownError("the run was taken down"))

    with pytest.raises(ParkRunTakenDownError, match="the run was taken down"):
        await resume_model_call("q1", "blue")

    assert await pause_index().read_resolution(_THREAD_KEY, step) is None
    assert await pause_index().live_steps(_THREAD_KEY) == [step]


async def test_a_resumed_run_whose_turn_was_superseded_ends_aborted(rig: Rig) -> None:
    step = await _resumed_into(rig, TurnSupersededError("m2"))
    aborted = RunFailed(outcome={"status": "aborted", "reason": "TurnSupersededError"})

    assert await resume_model_call("q1", "blue") == aborted

    record = await pause_index().read_resolution(_THREAD_KEY, step)
    assert record is not None
    assert (record.resolution, record.value) == ("aborted", aborted)
    assert await pause_index().live_steps(_THREAD_KEY) == []


@textless_errors
async def test_a_resumed_run_that_raises_an_error_that_gives_no_text_ends_failed(rig: Rig, error: Exception) -> None:
    def fails() -> None:
        raise error

    step = await _paused(rig, asking_tool("q1"), RigTool(name="fails", run=fails))
    rig.script(call("fails", "c9"))
    name = type(error).__name__
    outcome = {"status": "error", "error_type": name, "error": name}

    assert await resume_model_call("q1", "blue") == RunFailed(outcome=outcome)
    record = await pause_index().read_resolution(_THREAD_KEY, step)
    assert record is not None
    assert (record.resolution, record.value) == ("terminal", RunFailed(outcome=outcome))


_COLOUR = {"title": "Colour", "type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}


@pytest.fixture
def traced(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The output each drive recorded on its run's trace, in order."""
    outputs: list[Any] = []
    opened = run.open_run_trace

    @contextlib.contextmanager
    def _opened(**arguments: Any) -> Iterator[Any]:
        with opened(**arguments) as root:

            def _record(output: Any) -> None:
                outputs.append(output)
                root.record_output(output)

            yield SimpleNamespace(context=root.context, record_output=_record)

    monkeypatch.setattr(run, "open_run_trace", _opened)
    return outputs


@pytest.mark.parametrize(
    ("fields", "reply", "end"),
    [
        ({}, answer("blue it is"), "blue it is"),
        (
            {"response_format": _COLOUR},
            answer(tool_calls=[{"id": "r1", "name": "Colour", "args": {"name": "blue"}}]),
            {"name": "blue"},
        ),
    ],
    ids=["text", "structured"],
)
async def test_a_redelivery_after_the_graphs_end_answers_with_the_stored_answer_and_records_its_output(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, traced: list[Any], fields: dict[str, Any], reply: AIMessage, end: Any
) -> None:
    await _paused(rig, asking_tool("q1"), **fields)
    rig.script(reply)

    async def _lost(*_arguments: Any, **_named: Any) -> None:
        raise ConnectionError("the pause index is out of reach")

    with monkeypatch.context() as patched:
        patched.setattr(ParkIndex, "finalize", _lost)
        with pytest.raises(ConnectionError):
            await resume_model_call("q1", "blue")
    thread: Any = {"configurable": {"thread_id": _STORED_NAME}}
    before = [point.checkpoint["id"] for point in rig.savers[DURABLE].list(thread)]
    model = rig.script(answer("asked again"))
    traced.clear()

    assert await resume_model_call("q1", "blue") == end

    assert model.sent == []
    assert [point.checkpoint["id"] for point in rig.savers[DURABLE].list(thread)] == before
    assert traced == [end]


async def test_a_resume_of_a_thread_that_holds_no_checkpoint_fails_naming_the_thread(rig: Rig) -> None:
    await _paused(rig, asking_tool("q1"))
    await rig.savers[DURABLE].adelete_thread(_STORED_NAME)
    model = rig.script(answer("an answer of no run"))

    failed = await resume_model_call("q1", "blue")

    assert failed == RunFailed(
        outcome={
            "status": "error",
            "error_type": "PausedCheckpointMissingError",
            "error": f"model call thread {_STORED_NAME!r} holds no stored checkpoint to resume",
        }
    )
    assert model.sent == []


async def test_a_resume_whose_tool_was_deleted_while_it_waited_fails_at_once_naming_the_tool(rig: Rig) -> None:
    step = await _paused(rig, asking_tool("q1"), RigTool(name="helper", run=lambda: "helped"))
    del rig.tools.tools["helper"]
    model = rig.script(answer("never asked"))

    failed = await resume_model_call("q1", "blue")

    assert failed == RunFailed(
        outcome={"status": "error", "error_type": "UnreachedToolError", "error": "unknown tool: helper"}
    )
    record = await pause_index().read_resolution(_THREAD_KEY, step)
    assert record is not None
    assert (record.resolution, record.value) == ("terminal", failed)
    assert await pause_index().live_steps(_THREAD_KEY) == []
    assert model.sent == []


async def _ends_at_once_with(rig: Rig, step: str, error_type: str, words: str) -> None:
    """Answer ``q1``: its run ends failed at once with that error, recorded and told again, its model asked nothing."""
    model = rig.script(answer("never asked"))

    failed = await resume_model_call("q1", "blue")

    assert isinstance(failed, RunFailed)
    assert (failed.outcome["status"], failed.outcome["error_type"]) == ("error", error_type)
    assert words in failed.outcome["error"]
    record = await pause_index().read_resolution(_THREAD_KEY, step)
    assert record is not None
    assert (record.resolution, record.value) == ("terminal", failed)
    assert await pause_index().live_steps(_THREAD_KEY) == []
    assert await resume_model_call("q1", "blue") == failed
    assert model.sent == []


@pytest.mark.parametrize(
    "fails",
    [
        "tai42_kit.interactions.park_index.DriveLease.begin",
        f"{resume_model_call.__module__}.build_loop_parts",
        "tai42_skeleton.operations.model_call.run.thread_saver",
    ],
    ids=["the mark that it began", "the loop it is built into", "the store of its thread"],
)
@pytest.mark.parametrize(
    "failure",
    [
        RedisConnectionError("the store is away"),
        sqlite3.OperationalError("database is locked"),
        PermissionError("the store is denied"),
    ],
    ids=["out of reach", "unclassified", "denied"],
)
async def test_a_resume_that_fails_before_its_run_begins_ends_it_failed_at_once_with_that_cause(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, fails: str, failure: Exception
) -> None:
    async def raises(*_arguments: Any) -> None:
        raise failure

    step = await _paused(rig, asking_tool("q1"))
    monkeypatch.setattr(fails, raises)

    await _ends_at_once_with(rig, step, type(failure).__name__, str(failure))


async def test_a_resume_whose_secrets_variable_is_gone_ends_its_run_failed_at_once_naming_the_variable(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RIG_MODEL_KEY", "k")
    key = ReferencedSecret("k", "!ENV ${RIG_MODEL_KEY}")
    step = await _paused(rig, asking_tool("q1"), llm_kwargs={"api_key": key})
    monkeypatch.delenv("RIG_MODEL_KEY")

    await _ends_at_once_with(rig, step, "ValueError", "set RIG_MODEL_KEY")


async def test_a_resume_whose_providers_key_is_gone_ends_its_run_failed_at_once_naming_the_key(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    step = await _paused(rig, asking_tool("q1"), llm_provider="openai")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    models._cached_llm.cache_clear()
    monkeypatch.setattr(call_model, "get_llm_async", models.get_llm_async)

    await _ends_at_once_with(rig, step, "OpenAIError", "OPENAI_API_KEY")


async def _stopped_before_its_run_begins(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, *, loses_its_thread: bool, redelivered: bool
) -> Any:
    """What the resume of ``q1`` comes to that is stopped right before its run begins: its thread lost, or cancelled."""
    reached = asyncio.Event()

    async def hangs(*_arguments: Any) -> None:
        reached.set()
        await asyncio.Event().wait()

    refresh_at_once(monkeypatch)
    declared = set_drive_redelivery(redelivered)
    try:
        with monkeypatch.context() as patched:
            patched.setattr(DriveLease, "begin", hangs)
            resumed = asyncio.create_task(resume_model_call("q1", "blue"))
            await wait_reached(reached, "the resume's mark that its run began")
            if loses_its_thread:
                await rig.redis.delete(drive_key("t"))
            else:
                resumed.cancel()
            [came_to] = await asyncio.gather(resumed, return_exceptions=True)
            return came_to
    finally:
        reset_drive_redelivery(declared)


@pytest.mark.parametrize("loses_its_thread", [True, False], ids=["its thread lost", "cancelled"])
async def test_a_resume_nobody_redelivers_that_is_stopped_before_its_run_begins_ends_it(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, loses_its_thread: bool
) -> None:
    step = await _paused(rig, asking_tool("q1"))
    model = rig.script(answer("never asked"))

    came_to = await _stopped_before_its_run_begins(
        rig, monkeypatch, loses_its_thread=loses_its_thread, redelivered=False
    )

    record = await pause_index().read_resolution(_THREAD_KEY, step)
    assert record is not None
    if loses_its_thread:
        assert record.resolution == "terminal"
        assert came_to == record.value
        assert came_to.outcome["error_type"] == "ThreadDriveLostError"
    else:
        assert isinstance(came_to, asyncio.CancelledError)
        assert record.resolution == "aborted"
        assert record.value == RunFailed(outcome={"status": "aborted", "reason": "CancelledError"})
    assert await pause_index().live_steps(_THREAD_KEY) == []
    assert model.sent == []


@pytest.mark.parametrize("loses_its_thread", [True, False], ids=["its thread lost", "cancelled"])
async def test_a_resume_the_platform_redelivers_that_is_stopped_before_its_run_begins_is_driven_when_given_again(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, loses_its_thread: bool
) -> None:
    step = await _paused(rig, asking_tool("q1"))
    unasked = rig.script(answer("too early"))

    came_to = await _stopped_before_its_run_begins(
        rig, monkeypatch, loses_its_thread=loses_its_thread, redelivered=True
    )

    assert isinstance(came_to, ThreadDriveLostError if loses_its_thread else asyncio.CancelledError)
    assert unasked.sent == []
    assert await pause_index().live_steps(_THREAD_KEY) == [step]

    rig.models.clear()
    rig.script(answer("blue it is"))
    assert await resume_model_call("q1", "blue") == "blue it is"


async def test_the_requests_made_before_a_pause_count_against_the_calls_step_bound(rig: Rig) -> None:
    await _paused(rig, asking_tool("q1"), RigTool(name="look", run=lambda: "seen"), max_steps=2)
    model = rig.script(call("look", "c9"), answer("past the bound"))

    end = await resume_model_call("q1", "blue")

    assert isinstance(end, RunFailed)
    assert end.outcome["error"] == "the model call reached its step bound (2) without an answer"
    assert len(model.sent) == 1


async def test_the_requests_made_are_counted_on_over_every_pause_of_a_call(rig: Rig) -> None:
    await _paused(rig, asking_tool("q1"), max_steps=2)
    rig.tools.add(asking_tool("q2"))
    rig.script(call("ask", "c2"))
    assert isinstance(await resume_model_call("q1", "blue"), SuspendedInteraction)
    model = rig.script(answer("past the bound"))

    assert isinstance(await resume_model_call("q2", "red"), RunFailed)

    assert model.sent == []


async def test_a_paused_stop_tool_ends_the_run_with_no_answer_once_its_answer_lands(rig: Rig) -> None:
    await _paused(rig, asking_tool("q1"), stop_after_tools=["ask"])
    entry = await pause_index().read_entry("q1")
    assert entry is not None
    assert entry["call"]["stop_after_tools"] == ["ask"]
    model = rig.script(answer("never asked"))

    assert await resume_model_call("q1", "blue") is None

    assert model.sent == []
    assert rig.lines()[-1] == ("tool", "blue")


async def test_a_paused_stop_tool_that_comes_back_failed_is_answered_by_the_model(rig: Rig) -> None:
    await _paused(rig, asking_tool("q1"), stop_after_tools=["ask"])
    model = rig.script(answer("nobody could be asked"))

    assert await resume_model_call("q1", park_error_answer("the run failed")) == "nobody could be asked"

    assert len(model.sent) == 1
