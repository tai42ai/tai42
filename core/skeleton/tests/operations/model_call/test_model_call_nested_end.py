"""The end of a run nested in a model call, read by the model as its call's result: the JSON value of a nested call
that paused is the same text as that of one that did not, and a call waited for in the background wakes the model as
one made in place does."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.interactions import SuspendedInteraction

from ..._fakes.scripted_chat import ScriptedChatModel, answer
from ..._fakes.worker_task_door import serve_task_branches
from ._another_driver import sent_to_doors
from ._asking_platform import ALICE, AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE
from ._state_bound import state_bound_door, updates_out_of_reach

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_COLOUR = {
    "title": "Colour",
    "type": "object",
    "properties": {"name": {"type": "string"}, "shades": {"type": "array", "items": {"type": "integer"}}},
}


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        await started.saved_call("nested", tools=["ask"], response_format=_COLOUR)
        yield started


def _read_result(model: ScriptedChatModel, request: int) -> tuple[str, Any]:
    """The status and the content of the one tool result the model's ``request`` was sent."""
    [line] = [message for message in model.sent[request] if isinstance(message, ToolMessage)]
    return line.status, line.content


async def test_a_json_value_after_a_pause_reads_as_the_unpaused_one(platform: AskingPlatform) -> None:
    nested_call = step(tool_call("nested", input={"text": "which colour?"}))
    nested_end = step({"id": "r1", "name": "Colour", "args": {"name": "blåe", "shades": [1, 2]}})
    outer = {"input": {"text": "go"}, "checkpoint_provider": DURABLE, "tools": ["nested"]}

    unpaused = platform.stores.script(nested_call, answer("done"))
    platform.stores.script(nested_end)
    assert await platform.run(**outer, thread="unpaused") == "done"

    platform.stores.script(nested_call)
    platform.stores.script(step(ask_call("n1")))
    assert isinstance(await platform.run(**outer, thread="paused"), SuspendedInteraction)
    platform.stores.script(nested_end)
    resumed = platform.stores.script(answer("done"))
    [question] = await platform.questions()
    await platform.answer(question, "blue")

    expected = ("success", '{"name": "blåe", "shades": [1, 2]}')
    assert _read_result(unpaused, 1) == expected
    assert _read_result(resumed, 0) == expected
    assert await platform.waiting_outcomes() == [("finished", "done")]


async def _waited_in_background(platform: AskingPlatform, **options: Any) -> str:
    """Pause a model call on its nested call's waited background version, given ``options``; the question asked."""
    fixed = {"tools": ["ask"], "checkpoint_provider": DURABLE, "thread": "background"}
    await platform.app.preset_manager.register("background", "model_call", fixed, [["sync_task"]], "The saved call.")
    platform.stores.script(
        step(tool_call("background_sync_task", input={"text": "which colour?"}, **options)),
    )
    platform.stores.script(step(ask_call("n1")))
    outer = {"input": {"text": "go"}, "checkpoint_provider": DURABLE, "tools": ["background_sync_task"]}
    assert isinstance(await platform.run(**outer, thread="outer"), SuspendedInteraction)
    [question] = await platform.questions()
    return question


async def test_the_answer_to_a_waited_background_call_wakes_the_call_that_waits(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve_task_branches(monkeypatch, ALICE)
    question = await _waited_in_background(platform)
    platform.stores.script(answer("blue it is"))
    resumed = platform.stores.script(answer("done"))

    await platform.answer(question, "blue")

    assert await platform.waiting_outcomes() == [("finished", "done")]
    assert _read_result(resumed, 0) == ("success", "blue it is")


async def test_a_run_woken_by_a_waited_background_call_ends_at_its_door_and_writes_its_state_once(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve_task_branches(monkeypatch, ALICE)
    sent = sent_to_doors(platform)
    updated_from = updates_out_of_reach(monkeypatch, 0)
    with state_bound_door("holders"):
        question = await _waited_in_background(platform)
    platform.stores.script(answer("blue it is"))
    platform.stores.script(answer("done"))

    await platform.answer(question, "blue")

    assert sent == [("holders", "succeeded", "done")]
    assert updated_from == ["done"]


_SHAPE = '"shaped " + .'


async def _shaped_in_background(platform: AskingPlatform, shaped_by: str) -> str:
    """The tool that waits for a saved call in the background, the text shaped by the call's preset or one around it."""
    register = platform.app.preset_manager.register
    fixed = {"tools": ["ask"], "checkpoint_provider": DURABLE, "thread": "background"}
    if shaped_by == "the call":
        await register("background", "model_call", fixed, [["sync_task"]], "The saved call.", output_map=_SHAPE)
        return "background_sync_task"
    await register("background", "model_call", fixed, [["sync_task"]], "The saved call.")
    await register("around", "background_sync_task", {}, [], "The waited call.", output_map=_SHAPE)
    return "around"


@pytest.mark.usefixtures("every_preset_has_an_owner")
@pytest.mark.parametrize("shaped_by", ["the call", "one around it"])
async def test_a_waited_background_call_that_paused_wakes_the_call_that_waits_with_its_shaped_end(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, shaped_by: str
) -> None:
    serve_task_branches(monkeypatch, ALICE)
    name = await _shaped_in_background(platform, shaped_by)
    platform.stores.script(step(tool_call(name, input={"text": "which colour?"})))
    platform.stores.script(step(ask_call("n1")))
    await platform.run(input={"text": "go"}, checkpoint_provider=DURABLE, tools=[name], thread="outer")
    [question] = await platform.questions()
    platform.stores.script(answer("blue"))
    resumed = platform.stores.script(answer("done"))

    await platform.answer(question, "blue")

    assert _read_result(resumed, 0) == ("success", "shaped blue")


@pytest.mark.usefixtures("every_preset_has_an_owner")
@pytest.mark.parametrize("shaped_by", ["the call", "one around it"])
async def test_a_waited_background_call_that_paused_ends_at_the_door_with_its_shaped_end(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, shaped_by: str
) -> None:
    serve_task_branches(monkeypatch, ALICE)
    sent = sent_to_doors(platform)
    updated_from = updates_out_of_reach(monkeypatch, 0)
    name = await _shaped_in_background(platform, shaped_by)
    platform.stores.script(step(ask_call("n1")))
    with state_bound_door("holders"):
        await platform.run(name, input={"text": "which colour?"})
    [question] = await platform.questions()
    platform.stores.script(answer("blue"))

    await platform.answer(question, "blue")

    assert sent == [("holders", "succeeded", "shaped blue")]
    assert updated_from == ["shaped blue"]


async def test_the_callback_of_a_waited_background_call_follows_that_calls_own_end(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    door = serve_task_branches(monkeypatch, ALICE)
    followed: list[str] = []

    @platform.app.tools.tool(force=True)
    async def follower(got: str) -> None:
        """Record what the callback was run over."""
        followed.append(got)

    callback = {"expr": {"content": "{got: .}"}, "tool": "follower"}
    question = await _waited_in_background(platform, callback_kwargs=callback)
    platform.stores.script(answer("blue it is"))
    platform.stores.script(answer("done"))

    await platform.answer(question, "blue")
    await door.jobs_ended()

    assert followed == ["blue it is"]
    assert await platform.waiting_outcomes() == [("finished", "done")]
