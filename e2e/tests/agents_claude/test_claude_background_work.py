"""Background work of a ``claude_code`` engine on the holder's side, its engine and Claude Code real and its model
scripted: work started and finished inside its turn, work finishing after its turn ended under the turn that started
it, a background agent's bridge call attributed to its work, a result past the platform's bound carrying the path of
the whole, and work still open when the engine ends lost with the engine. An event of a work closed since is a state
only the scripted engine reaches."""

from __future__ import annotations

import signal
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_driving import close, event, events_named, state
from tai42_e2e.stack import TaiStack

from ._claude_support import (
    BASH_ALLOWED,
    DONE,
    claude_session,
    kind_events,
    platform_call,
    playing,
    sent_turn,
    session_workspace,
    signal_engine_daemon,
    signed_in,
    steps,
    tool_call,
    turn_ended,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

_WORK = "task-1"
_STARTED = {"event": "background.started", "data": {"work_id": _WORK, "label": "Review the change"}}

#: A reply of the model's to a turn a task's end begins.
_NOTED = {"content": "noted"}


def _finished(result: str, *, of_work: bool, **data: Any) -> dict[str, Any]:
    finished = {"work_id": _WORK, "ok": True, "result": result, **data}
    return {"event": "background.finished", "data": finished, **({"work_id": _WORK} if of_work else {})}


def _background(command: str, label: str = "Review the change") -> dict[str, Any]:
    """The model's reply that runs ``command`` in the background."""
    return tool_call("Bash", command=command, run_in_background=True, description=label)


async def _session(stack: TaiStack, uniq: Callable[[str], str], **fields: Any) -> tuple[Any, str]:
    api = await signed_in(stack, uniq)
    return api, await claude_session(api, uniq, keep_running=True, kind_settings=BASH_ALLOWED, **fields)


async def test_work_started_and_finished_inside_its_turn_is_the_turn_s(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    # The turn waits in the foreground past the background command's end.
    wait = tool_call("Bash", command="sleep 4", description="Wait")
    llm_stub.script([_background("echo reviewed"), wait, DONE, _NOTED])
    api, session_id = await _session(claude_agent_stack, uniq)
    number = await sent_turn(api, session_id, "review it")
    await turn_ended(api, session_id, number)

    work = [(name, data) for name, data in await kind_events(api, session_id, number) if name.startswith("background")]
    (started, startdata), (finished, finishdata) = work
    assert (started, startdata["label"]) == ("background.started", "Review the change")
    assert (finished, finishdata["work_id"], finishdata["ok"]) == ("background.finished", startdata["work_id"], True)
    assert "reviewed" in finishdata["result"]
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_work_finishing_after_its_turn_is_written_under_the_turn_that_started_it(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([_background("sleep 2; echo reviewed"), DONE, _NOTED])
    api, session_id = await _session(claude_agent_stack, uniq)
    number = await sent_turn(api, session_id, "review it")
    await turn_ended(api, session_id, number)

    started = await event(api, session_id, "background.started")
    finished = await event(api, session_id, "background.finished")
    assert (finished["turn"], finished["work_id"]) == (number, started["data"]["work_id"])
    assert "reviewed" in finished["data"]["result"]
    await turn_ended(api, session_id, number + 1)
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_bridge_call_of_a_background_agent_runs_under_the_turn_that_started_its_work(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    prompt = "Echo from the work"
    agent = tool_call(
        "Agent", description="Echo", prompt=prompt, subagent_type="general-purpose", run_in_background=True
    )
    llm_stub.script([agent, DONE, _NOTED])
    llm_stub.script_agent(prompt, [platform_call("e2e_echo", payload="from the work"), {"content": "echoed"}])
    api, session_id = await _session(claude_agent_stack, uniq, tools=["e2e_echo"])
    number = await sent_turn(api, session_id, "echo in the background")

    started = await event(api, session_id, "background.started")
    work_id = started["data"]["work_id"]
    made = await event(api, session_id, "bridge.call")
    assert (made["turn"], made["work_id"]) == (number, work_id)
    result = await event(api, session_id, "bridge.result")
    assert (result["turn"], result["work_id"], result["data"]["ok"]) == (number, work_id, True)
    finished = await event(api, session_id, "background.finished")
    assert (finished["turn"], finished["work_id"]) == (number, work_id)
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_result_past_the_platform_s_bound_carries_the_path_of_the_whole(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    with deployment_settings(claude_agent_stack, {"TAI_SESSIONS_EVENT_RESULT_MAX_BYTES": "256"}):
        llm_stub.script([_background("seq 1 1000"), DONE, _NOTED])
        api, session_id = await _session(claude_agent_stack, uniq)
        number = await sent_turn(api, session_id, "count")
        await turn_ended(api, session_id, number)

        finished = await event(api, session_id, "background.finished")
        assert finished["turn"] == number
        result, path = finished["data"]["result"], finished["data"]["result_path"]
        assert len(result.encode()) <= 256
        whole = (session_workspace(claude_agent_stack, session_id) / path).read_text(encoding="utf-8")
        assert whole.splitlines() == [str(n) for n in range(1, 1001)]
        await close(api, session_id)


async def test_work_open_when_the_engine_ends_is_lost_with_the_engine(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([_background("sleep 60"), DONE])
    api, session_id = await _session(claude_agent_stack, uniq)
    number = await sent_turn(api, session_id, "wait")
    await turn_ended(api, session_id, number)
    started = await event(api, session_id, "background.started")
    signal_engine_daemon(claude_agent_stack, session_id, signal.SIGKILL)

    lost = await event(api, session_id, "background.lost")
    assert (lost["turn"], lost["data"]) == (number, {"work_id": started["data"]["work_id"], "cause": "engine gone"})
    assert [frame["turn"] for frame in await events_named(api, session_id, "background.finished")] == []
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_an_event_of_work_closed_since_is_refused_by_the_platform_at_turn_0(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    late = {"event": "message.final", "data": {"text": "too late"}, "work_id": _WORK}
    number = await sent_turn(api, session_id, steps([_STARTED], after=[_finished("reviewed", of_work=True), late]))
    await turn_ended(api, session_id, number)

    refused = await event(api, session_id, "error")
    assert (refused["turn"], refused["data"]) == (0, {"code": "no_work", "message": f"work {_WORK} is not open"})
    assert [frame["turn"] for frame in await events_named(api, session_id, "background.finished")] == [number]
    assert not [frame for frame in await events_named(api, session_id, "message.final") if frame.get("work_id")]
    await state(api, session_id, "idle")
    await close(api, session_id)
