"""The retry choice of a model call: after which failures a tool its model calls is called once more."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from tai42_contract.interactions import RunFailed, SuspendedInteraction
from tai42_contract.retry import RetryLevel

from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call

from ..._fakes.scripted_chat import ScriptedChatModel, answer, call
from ._rig import DURABLE, Rig, RigStores, RigTool, asking_tool, bind_rig_stores, on_the_platform, rig_bound

_PRESET = {"name": "wait_again", "base_tool": "unanswered", "description": "Wait."}


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


@pytest.mark.usefixtures("preset_use_admitted", "door_context", "preset_manager_restored")
@pytest.mark.parametrize(
    ("tool", "own", "calls"),
    [
        ("unanswered", {}, 1),
        ("unanswered", {"retry": "not_known"}, 2),
        ("wait_again", {"retry": "not_known"}, 2),
        ("refused", {"retry": "not_known"}, 1),
        ("refused", {"retry": "returned_failure"}, 2),
    ],
)
async def test_a_tool_the_model_calls_is_called_once_more_as_the_call_says(
    monkeypatch: pytest.MonkeyPatch, tool: str, own: dict[str, Any], calls: int
) -> None:
    ran: list[str] = []

    async def unanswered() -> str:
        ran.append("unanswered")
        raise TimeoutError("nobody answered")

    async def refused() -> str:
        ran.append("refused")
        raise ValueError("refused")

    stores = RigStores()
    bind_rig_stores(monkeypatch, stores)
    model = stores.script(call(tool), answer("it failed"))
    async with on_the_platform(monkeypatch) as app:
        for body in (unanswered, refused):
            app.tools.tool(force=True, name=body.__name__, description="Fail.")(body)
        given = {"input": {"text": "go"}, "tools": ["unanswered", "refused"], "presets": [_PRESET], **own}
        assert await app.tools.run_tool("model_call", given) == "it failed"
    assert len(ran) == calls
    assert len(model.sent) == 2


async def test_a_call_that_chooses_nothing_binds_its_tools_at_the_default(rig: Rig) -> None:
    rig.tools.add(RigTool(name="clock", run=lambda: "noon"))
    rig.script(answer("done"))
    await rig.call(input={"text": "hi"}, tools=["clock"])
    assert rig.tools.bound_at == [RetryLevel.NEVER_REACHED]


async def _paused(rig: Rig, **own: Any) -> ScriptedChatModel:
    rig.tools.add(asking_tool("q1"))
    rig.script(call("ask"))
    paused = await rig.call(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"], **own)
    assert isinstance(paused, SuspendedInteraction)
    return rig.script(answer("blue it is"))


async def test_a_paused_call_goes_on_at_the_choice_it_was_made_with(rig: Rig) -> None:
    await _paused(rig, retry="returned_failure")

    assert await resume_model_call("q1", "blue") == "blue it is"

    assert rig.tools.bound_at == [RetryLevel.RETURNED_FAILURE, RetryLevel.RETURNED_FAILURE]


async def test_a_paused_call_stored_without_its_choice_ends_failed_and_binds_no_tool(rig: Rig) -> None:
    model = await _paused(rig)
    index = pause_index()
    stored = await index.read_entry("q1")
    assert stored is not None
    del stored["call"]["retry"]
    await rig.redis.set(index.entry_key("q1"), json.dumps(stored), keepttl=True)
    rig.tools.bound_at.clear()

    failed = await resume_model_call("q1", "blue")

    assert isinstance(failed, RunFailed)
    assert failed.outcome["error"].startswith("1 validation error for LoopFields\nretry\n  Field required")
    assert rig.tools.bound_at == []
    assert model.sent == []
