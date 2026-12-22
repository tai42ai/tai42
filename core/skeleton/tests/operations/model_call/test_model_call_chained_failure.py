"""The failed end of a run nested in a paused model call, read by the model as its call's error: the run's outcome
rendered whole, and never the reply the end carries for the participant."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.interactions import (
    ChainedResume,
    RunFailed,
    SuspendedInteraction,
    get_chained_resume,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.interactions.outcome_text import failed_outcome_text
from tai42_kit.interactions.park_adoption import fire_terminal_chain

from ..._fakes.scripted_chat import answer
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_OUTCOME = {"status": "failed", "detail": {"stage": "lookup", "why": "no such résumé"}}
_REPLY = "Sorry, something went wrong on our side."


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


def _serve_failing_driver(platform: AskingPlatform) -> None:
    """Serve ``lookup``, a tool of another driver: it pauses on a person's question, and its answer ends it failed."""
    held: list[ChainedResume] = []

    @platform.app.tools.tool(force=True, name="lookup_resume", meta={TOOL_META_PAUSES: True})
    async def lookup_resume(interaction_id: str, ask_result: Any, answered_by: str) -> Any:
        """End the run failed, along the chain it answers to."""
        return await fire_terminal_chain(held[0], RunFailed(outcome=_OUTCOME, reply=_REPLY))

    @platform.app.tools.tool(force=True, name="lookup", meta={TOOL_META_PAUSES: True})
    async def lookup() -> Any:
        """Ask a person, then go on."""
        routing = get_chained_resume()
        assert routing is not None
        held.append(routing)
        token = set_resume_continuation_tool("lookup_resume")
        try:
            return await platform.app.tools.run_tool("ask", ask_call("n1")["args"])
        finally:
            reset_resume_continuation_tool(token)


async def test_the_model_reads_the_failed_outcome_whole_and_not_its_reply(platform: AskingPlatform) -> None:
    _serve_failing_driver(platform)
    platform.stores.script(step(tool_call("lookup")))
    paused = await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["lookup"])
    assert isinstance(paused, SuspendedInteraction)
    [question] = await platform.questions()
    resumed = platform.stores.script(answer("went on without it"))

    await platform.answer(question, "blue")

    [line] = [message for message in resumed.sent[0] if isinstance(message, ToolMessage)]
    assert (line.status, line.content) == ("error", failed_outcome_text(_OUTCOME))
    assert all(_REPLY not in str(message.content) for message in resumed.sent[0])
    assert await platform.waiting_outcomes() == [("finished", "went on without it")]
