"""The end of a call a model call holds: fired once at the holder's chain delivery, succeeded or failed, however often
it is delivered, and admitted under every call the holder is nested in."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import pytest
from tai42_contract.interactions import SuspendedInteraction, reset_drive_redelivery, set_drive_redelivery

from tai42_skeleton.interactions import park_lineage
from tai42_skeleton.operations.model_call.names import MODEL_CALL_CHAIN_DELIVERY_TOOL
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call

from ..._fakes.scripted_chat import answer
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_NO_PROVIDER = "the nested provider is out of reach"


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


def _fired_at_holders(platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The status of every end fired at a model call that holds another, in order."""
    run_tool, fired = platform.app.tools.run_tool, []

    async def _run_tool(tool: str, *arguments: Any, **named: Any) -> Any:
        if tool == MODEL_CALL_CHAIN_DELIVERY_TOOL:
            fired.append(arguments[0]["status"])
        return await run_tool(tool, *arguments, **named)

    monkeypatch.setattr(platform.app.tools, "run_tool", _run_tool)
    return fired


async def _held_and_paused(platform: AskingPlatform) -> str:
    """A call on ``t`` holding a saved call on ``n`` paused on a person's question; the question."""
    await platform.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("nested", input={"text": "ask"})))
    platform.stores.script(step(ask_call("n1")))
    assert isinstance(
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested"]),
        SuspendedInteraction,
    )
    [question] = await platform.questions()
    return question


@pytest.mark.parametrize(
    ("nested_end", "status"),
    [(answer("nested done"), "succeeded"), (ConnectionError(_NO_PROVIDER), "failed")],
    ids=["ended-well", "failed"],
)
async def test_the_holder_is_fired_the_held_calls_end_once(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, nested_end: Any, status: str
) -> None:
    question = await _held_and_paused(platform)
    fired = _fired_at_holders(platform, monkeypatch)
    platform.stores.script(nested_end)
    holder = platform.stores.script(answer("went on"))

    await platform.answer(question, "blue")
    await platform.redeliver_due()
    redelivery = set_drive_redelivery(True)
    try:
        await resume_model_call(question, "blue")
    finally:
        reset_drive_redelivery(redelivery)

    assert fired == [status]
    assert len(holder.sent) == 1
    assert await platform.waiting_outcomes() == [("finished", "went on")]
    assert [await platform.live_steps(thread) for thread in ("n", "t")] == [[], []]


@contextmanager
def _admitted_lineages(monkeypatch: pytest.MonkeyPatch, seen: list[tuple[str, ...]]) -> Iterator[None]:
    """Record the chain keys each fire inside the platform's drive is admitted under."""
    admitted = park_lineage.chain_keys_admitted

    @contextmanager
    def _recorded(chain_keys: Sequence[str]) -> Iterator[None]:
        seen.append(tuple(chain_keys))
        with admitted(chain_keys):
            yield

    monkeypatch.setattr(park_lineage, "chain_keys_admitted", _recorded)
    yield


async def test_a_holder_three_calls_deep_is_fired_the_end_admitted_under_its_whole_lineage(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    await platform.saved_call("leaf", tools=["ask"], thread="l", checkpoint_provider=DURABLE)
    await platform.saved_call("inner", tools=["leaf"], thread="i", checkpoint_provider=DURABLE)
    await platform.saved_call("middle", tools=["inner"], thread="m", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("middle", input={"text": "go"})))
    platform.stores.script(step(tool_call("inner", input={"text": "go"})))
    platform.stores.script(step(tool_call("leaf", input={"text": "go"})))
    platform.stores.script(step(ask_call("l1")))
    assert isinstance(
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["middle"]),
        SuspendedInteraction,
    )
    [question] = await platform.questions()
    [inner] = await platform.waiting_on(question)
    for done in ("leaf done", "inner done", "middle done", "outer done"):
        platform.stores.script(answer(done))
    seen: list[tuple[str, ...]] = []

    with _admitted_lineages(monkeypatch, seen):
        await platform.answer(question, "blue")

    assert len(seen[0]) == 3
    assert seen[0][-1] == inner.chain_key
    assert await platform.waiting_outcomes() == [("finished", "outer done")]
    assert platform.tool_lines("i") == ["leaf done"]
