"""A model call's ask of its caller, judged by the declaration of whoever waits for the run at that moment: the holder's
or the resumer's where one waits, else the door's the question stored."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from langchain_core.messages import ToolMessage
from tai42_contract.interactions import (
    CallerAskLanding,
    CallerAskNoLanding,
    RunTerminalFailed,
    SuspendedInteraction,
    declare_caller_ask_landing,
    declare_holder_caller_ask_landing,
)
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.interactions.outcome_text import failed_outcome_text

from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.operations.model_call.names import stored_thread_name
from tai42_skeleton.routers.model_call import call_model

from ..._fakes.scripted_chat import answer
from ..._http_requests import http_request
from ._another_driver import questions_of
from ._asking_platform import ALICE, ANSWERING_TOOLS, AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_CANNOT_LAND = CallerAskLanding(can_land=False, label="chat")
_LANDS = CallerAskLanding(can_land=True, label="holder")
_REFUSED = str(CallerAskNoLanding("chat"))
_REFUSED_END = {"status": "error", "error_type": "CallerAskRefusedError", "error": _REFUSED}
_BLUE = '{"answer": "blue", "reply_to": null, "params": null}'


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


def _on(thread: str = "t", **over: Any) -> dict[str, Any]:
    """A call's arguments on ``thread``, the durable store its own."""
    return {"input": {"text": "go"}, "thread": thread, "checkpoint_provider": DURABLE, **over}


def _messages(platform: AskingPlatform, thread: str = "t") -> list[Any]:
    latest = platform.stores.savers[DURABLE].get_tuple(
        {"configurable": {"thread_id": stored_thread_name("alice", thread)}}
    )
    assert latest is not None
    return latest.checkpoint["channel_values"]["messages"]


def _serve_holder(platform: AskingPlatform, landing: CallerAskLanding) -> None:
    """Serve ``hold``, a tool that runs ``nested`` and declares ``landing`` while it waits for it."""

    @platform.app.tools.tool(force=True, name="hold", meta={TOOL_META_PAUSES: True})
    async def hold() -> Any:
        """Run the nested call under the holder's declaration."""
        with declare_holder_caller_ask_landing(landing):
            return await platform.app.tools.run_tool("nested", {"input": {"text": "ask"}})


async def test_a_reach_that_names_no_ask_starts_and_its_caller_ask_ends_the_run(platform: AskingPlatform) -> None:
    model = platform.stores.script(step(ask_call(to="caller")), answer("never"))
    with declare_caller_ask_landing(_CANNOT_LAND), pytest.raises(ToolError) as raised:
        await platform.run(**_on(tools="all-readable"))
    assert str(raised.value) == _REFUSED
    assert len(model.sent) == 1
    assert platform.tool_lines("t") == []
    assert await platform.questions() == []


async def test_a_nested_call_that_names_ask_ends_at_its_start_as_the_outer_calls_tool_error(
    platform: AskingPlatform,
) -> None:
    await platform.saved_call("nested", tools=["ask"])
    outer = platform.stores.script(step(tool_call("nested", input={"text": "in"})), answer("went on"))
    inner = platform.stores.script()

    with declare_caller_ask_landing(_CANNOT_LAND):
        assert await platform.run(**_on(tools=["nested"])) == "went on"

    assert inner.sent == []
    [line] = [message for message in outer.sent[1] if isinstance(message, ToolMessage)]
    assert (line.status, line.content) == ("error", _REFUSED)


async def test_the_tool_face_raises_the_refusals_text_and_never_the_signal(platform: AskingPlatform) -> None:
    await platform.saved_call("nested", tools=["ask"])
    platform.stores.script()
    with declare_caller_ask_landing(_CANNOT_LAND), pytest.raises(Exception, match="cannot land on 'chat'") as raised:
        await platform.run("nested", input={"text": "in"})
    assert isinstance(raised.value, ToolError)
    assert not isinstance(raised.value, RunTerminalFailed)
    assert str(raised.value) == _REFUSED


async def test_a_nested_run_that_asks_its_caller_once_resumed_ends_failed_and_the_outer_loop_goes_on(
    platform: AskingPlatform,
) -> None:
    await platform.saved_call("nested", tools=["as*"], thread="n", checkpoint_provider=DURABLE)
    outer = platform.stores.script(step(tool_call("nested", input={"text": "in"})))
    platform.stores.script(step(ask_call("n1")))
    with declare_caller_ask_landing(_CANNOT_LAND):
        assert isinstance(await platform.run(**_on(tools=["nested"])), SuspendedInteraction)
    assert len(outer.sent) == 1
    [question] = await platform.questions()
    platform.stores.script(step(ask_call("n2", to="caller")))
    resumed = platform.stores.script(answer("went on"))

    await platform.answer(question, "blue")

    [line] = [message for message in resumed.sent[0] if isinstance(message, ToolMessage)]
    assert (line.status, line.content) == ("error", failed_outcome_text(_REFUSED_END))
    assert await platform.questions() == [question]
    assert await platform.waiting_outcomes() == [("finished", "went on")]


@pytest.mark.parametrize("fail_fast", [False, True])
async def test_a_batch_whose_body_asks_its_caller_ends_the_model_call(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fail_fast: bool
) -> None:
    manifest = {
        "extensions_modules": ["tai42_toolbox.extensions.batch"],
        "tools": [
            {
                "title": "confirm",
                "module": "tests.operations.model_call._caller_asking_tool",
                "extensions": {"confirm": [["batch"]]},
            }
        ],
    }
    async with asking_platform(monkeypatch, fake_redis, manifest) as platform:
        items = [{"subject": "one", "ask": False}, {"subject": "two"}]
        model = platform.stores.script(
            step(tool_call("confirm_batch", params=items, fail_fast=fail_fast)), answer("never")
        )
        with declare_caller_ask_landing(_CANNOT_LAND), pytest.raises(ToolError) as raised:
            await platform.run(**_on(tools=["confirm_batch"]))
        assert str(raised.value) == _REFUSED
        assert len(model.sent) == 1
        assert platform.tool_lines("t") == []


async def test_a_held_call_that_names_ask_starts_and_pauses_for_a_holder_that_takes_the_question(
    platform: AskingPlatform,
) -> None:
    platform.stores.script(step(ask_call(to="caller")))
    with declare_caller_ask_landing(_CANNOT_LAND), declare_holder_caller_ask_landing(_LANDS):
        paused = await platform.run(**_on(tools=["ask"]))
    assert isinstance(paused, SuspendedInteraction)
    assert await platform.standing() == paused.caller_interaction_ids
    assert len(paused.caller_interaction_ids) == 1


async def test_a_held_calls_question_keeps_the_doors_declaration_for_a_resume_with_nobody_waiting(
    platform: AskingPlatform,
) -> None:
    platform.stores.script(step(ask_call("c1")))
    with declare_caller_ask_landing(_CANNOT_LAND), declare_holder_caller_ask_landing(_LANDS):
        assert isinstance(await platform.run(**_on(tools=["ask"])), SuspendedInteraction)
    [question] = await platform.questions()
    state = await platform.store.get_state(platform.redis, question)
    assert state is not None
    assert state.request.caller_ask_landing == _CANNOT_LAND
    platform.stores.script(step(ask_call("c2", to="caller")))

    await platform.answer(question, "blue")

    assert await platform.questions() == [question]
    assert await platform.waiting_outcomes() == [("failed", _REFUSED_END)]


async def test_a_call_re_entered_by_a_run_a_persons_answer_ended_is_refused_its_caller_ask(
    platform: AskingPlatform,
) -> None:
    await platform.saved_call("nested", tools=["as*"], thread="n", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("nested", input={"text": "in"})))
    platform.stores.script(step(ask_call("n1")))
    with declare_caller_ask_landing(_CANNOT_LAND):
        assert isinstance(await platform.run(**_on(tools=["nested", "as*"])), SuspendedInteraction)
    [question] = await platform.questions()
    platform.stores.script(answer("nested done"))
    platform.stores.script(step(ask_call("c2", to="caller")))

    await platform.answer(question, "blue")

    assert platform.tool_lines("t") == ["nested done"]
    assert await platform.questions() == [question]
    assert await platform.waiting_outcomes() == [("failed", _REFUSED_END)]


async def _paused_on_a_nested_caller_ask(platform: AskingPlatform) -> str:
    """A call on a door where no caller ask lands, paused on the caller's question of a run a holder below it holds."""
    await platform.saved_call("nested", tools=["as*"], thread="n", checkpoint_provider=DURABLE)
    _serve_holder(platform, _LANDS)
    platform.stores.script(step(tool_call("hold")))
    platform.stores.script(step(ask_call("n1", to="caller")))
    with declare_caller_ask_landing(_CANNOT_LAND):
        paused = await platform.run(**_on(tools=["hold", "as*"]))
    assert isinstance(paused, SuspendedInteraction)
    [question] = await platform.questions()
    platform.stores.script(answer("nested done"))
    platform.stores.script(step(ask_call("c2", to="caller")))
    return question


async def test_a_call_told_its_nested_runs_end_is_refused_its_caller_ask_at_its_own_door(
    platform: AskingPlatform,
) -> None:
    question = await _paused_on_a_nested_caller_ask(platform)
    with declare_caller_ask_landing(_CANNOT_LAND), pytest.raises(RunTerminalFailed) as raised:
        await platform.resume(question, "blue")
    assert raised.value.outcome == _REFUSED_END
    assert platform.tool_lines("t") == ["nested done"]
    assert await platform.questions() == [question]
    assert await platform.waiting_outcomes() == []


async def test_a_call_told_its_nested_runs_end_is_judged_by_its_own_door_and_not_by_the_resumer(
    platform: AskingPlatform,
) -> None:
    question = await _paused_on_a_nested_caller_ask(platform)
    with (
        declare_caller_ask_landing(_CANNOT_LAND),
        declare_holder_caller_ask_landing(_LANDS),
        pytest.raises(RunTerminalFailed) as raised,
    ):
        await platform.resume(question, "blue")
    assert raised.value.outcome == _REFUSED_END
    assert await platform.questions() == [question]
    assert await platform.waiting_outcomes() == []


@pytest.mark.parametrize("stored", [None, _CANNOT_LAND], ids=["the door claimed nothing", "the door cannot land"])
async def test_a_resumed_run_is_judged_by_the_declaration_of_the_resumer_that_waits(
    platform: AskingPlatform, stored: CallerAskLanding | None
) -> None:
    async def paused_on_its_caller(thread: str) -> str:
        platform.stores.script(step(ask_call("c1", to="caller")))
        with declare_caller_ask_landing(stored), declare_holder_caller_ask_landing(_LANDS):
            paused = await platform.run(**_on(thread, tools=["ask"]))
        assert isinstance(paused, SuspendedInteraction)
        platform.stores.script(step(ask_call("c2", to="caller")))
        return paused.interaction_id

    refused = await paused_on_its_caller("t")
    with declare_caller_ask_landing(_CANNOT_LAND), pytest.raises(RunTerminalFailed) as raised:
        await platform.resume(refused, "blue")
    assert raised.value.outcome == _REFUSED_END

    taken = await paused_on_its_caller("u")
    with declare_caller_ask_landing(_CANNOT_LAND), declare_holder_caller_ask_landing(_LANDS):
        outcome = await platform.resume(taken, "blue")
    assert outcome.kind == "asks"
    assert platform.tool_lines("u")[0] == _BLUE


@pytest.mark.parametrize("levels", [1, 2])
async def test_a_nested_runs_question_to_its_caller_is_handed_on_by_every_call_that_waits_for_it(
    platform: AskingPlatform, levels: int
) -> None:
    await platform.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
    held = "nested"
    if levels == 2:
        await platform.saved_call("middle", tools=["nested"], thread="m", checkpoint_provider=DURABLE)
        held = "middle"
    with declare_caller_ask_landing(_LANDS):
        platform.stores.script(step(tool_call(held, input={"text": "in"}), ask_call("c2", to="caller")))
        if levels == 2:
            platform.stores.script(step(tool_call("nested", input={"text": "in"})))
        platform.stores.script(step(ask_call("n1", to="caller"), ask_call("n2")))
        paused = await platform.run(**_on(tools=[held, "ask"]))

    assert isinstance(paused, SuspendedInteraction)
    own, inner = await questions_of(platform, "c2?", "n1?")
    assert sorted(paused.caller_interaction_ids) == sorted([own, inner])


@pytest.mark.usefixtures("door_context")
async def test_the_model_calls_own_door_hands_on_its_question_where_no_subject_is_named(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any
) -> None:
    async with asking_platform(monkeypatch, fake_redis, builtins=ANSWERING_TOOLS) as platform:
        with execution_identity_scope(ALICE):
            platform.stores.script(step(ask_call("c1", to="caller")))
            response = await call_model(
                http_request("POST", "/api/model-call", body=json.dumps(_on(tools=["ask"])).encode())
            )
            pause = json.loads(bytes(response.body))["data"]["pause"]
            assert pause["kind"] == "asks"
            [question] = pause["asks"]
            assert question["question"] == "c1?"

            platform.stores.script(answer("went on"))
            answered = await platform.app.tools.run_tool(
                "resume_parked", {"interaction_id": question["id"], "payload": "blue"}
            )
            assert (answered["kind"], answered["result"]) == ("result", "went on")
            assert platform.tool_lines("t") == [_BLUE]
