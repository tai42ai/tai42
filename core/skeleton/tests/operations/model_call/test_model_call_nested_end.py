"""The end of a run nested in a model call, read by the model as its call's result: the JSON value of a nested call
that paused is the same text as that of one that did not."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.interactions import SuspendedInteraction

from ..._fakes.scripted_chat import ScriptedChatModel, answer
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE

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
