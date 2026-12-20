"""A model call that cannot pause — its thread's store survives no restart, or the pause index has no Redis — over the
builtin ``ask`` and the platform's own interactions store.

An ask to come back later is refused to the model with the platform's text, nothing of it is stored, and the loop goes
on. With no Redis for the index the model call claims no pause of another driver's: such a run is given up by the
platform, its subject is told, and a sweep of the threads asks nothing of the index.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.interactions import reset_resume_continuation_tool, set_resume_continuation_tool
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.llm.checkpoint.liveness import live_thread_filters

from tai42_skeleton.interactions import reaper
from tai42_skeleton.operations.model_call import thread_store
from tai42_skeleton.operations.model_call.names import stored_thread_name
from tai42_skeleton.operations.model_call.pause.index import LIVE_THREAD_OWNER, pause_index_configured

from ..._fakes.scripted_chat import answer
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step
from ._rig import DURABLE, without_pause_index_redis

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_REFUSAL = "async ask requires a resuming driver (no resume_continuation_tool is bound)"

_NOT_DURABLE = "memory"


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


@pytest.fixture
def no_index(monkeypatch: pytest.MonkeyPatch, platform: AskingPlatform) -> None:
    """The platform's pause index left with no Redis."""
    without_pause_index_redis(monkeypatch)
    assert not pause_index_configured()


async def _assert_the_ask_is_refused_and_the_loop_goes_on(platform: AskingPlatform, **thread: Any) -> None:
    model = platform.stores.script(step(ask_call("c1")), answer("went on without an answer"))

    assert await platform.run(input={"text": "ask me"}, tools=["ask"], **thread) == "went on without an answer"

    [refused] = [message for message in model.sent[1] if isinstance(message, ToolMessage)]
    assert refused.status == "error"
    assert _REFUSAL in str(refused.content)
    assert await platform.questions() == []
    assert await platform.redis.zrange(platform.store.continuation_due_index_key, 0, -1) == []


async def test_on_a_store_that_survives_no_restart_a_thread_is_kept_and_its_ask_refused(
    platform: AskingPlatform,
) -> None:
    await _assert_the_ask_is_refused_and_the_loop_goes_on(platform, thread="t", checkpoint_provider=_NOT_DURABLE)

    again = platform.stores.script(answer("still here"))
    await platform.run(input={"text": "again"}, thread="t", checkpoint_provider=_NOT_DURABLE)
    assert [message.type for message in again.sent[0]][-5:] == ["human", "ai", "tool", "ai", "human"]


async def test_where_the_deployments_store_survives_no_restart_a_call_with_no_thread_keeps_none(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(thread_store, "durable_checkpoint_providers", lambda: frozenset())
    await _assert_the_ask_is_refused_and_the_loop_goes_on(platform)
    assert platform.stores.savers == {}


@pytest.mark.usefixtures("no_index")
async def test_with_no_index_redis_a_call_with_no_thread_keeps_none_and_its_ask_is_refused(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT", DURABLE)
    await _assert_the_ask_is_refused_and_the_loop_goes_on(platform)
    assert platform.stores.savers == {}
    assert platform.stores.finished == []


@pytest.mark.usefixtures("no_index")
async def test_with_no_index_redis_a_threads_ask_is_refused_and_its_next_call_waits_for_nothing(
    platform: AskingPlatform,
) -> None:
    await _assert_the_ask_is_refused_and_the_loop_goes_on(platform, thread="t", checkpoint_provider=DURABLE)

    platform.stores.script(answer("the next answer"))
    assert await platform.run(input={"text": "and now?"}, thread="t", checkpoint_provider=DURABLE) == "the next answer"


def _serve_another_driver(platform: AskingPlatform) -> None:
    """Serve ``lookup``, a tool of a driver that keeps no state: it pauses on a person's question."""

    @platform.app.tools.tool(force=True, name="lookup_resume", meta={TOOL_META_PAUSES: True})
    async def lookup_resume(interaction_id: str, ask_result: Any, answered_by: str) -> Any:
        """Fail before the answer is driven."""
        raise ConnectionError("the driver is out of reach")

    @platform.app.tools.tool(force=True, name="lookup", meta={TOOL_META_PAUSES: True})
    async def lookup() -> Any:
        """Ask a person, then go on."""
        token = set_resume_continuation_tool("lookup_resume")
        try:
            return await platform.app.tools.run_tool("ask", ask_call("n1")["args"])
        finally:
            reset_resume_continuation_tool(token)


@pytest.mark.usefixtures("no_index")
async def test_with_no_index_redis_another_drivers_pause_is_cancelled(platform: AskingPlatform) -> None:
    _serve_another_driver(platform)
    await platform.run("lookup")
    [question] = await platform.questions()

    await platform.cancel(question)

    assert await platform.standing() == []
    assert await platform.store.read_kill_due(platform.redis, question) is None


@pytest.mark.usefixtures("no_index")
async def test_with_no_index_redis_another_drivers_pause_is_given_up_by_the_platform(platform: AskingPlatform) -> None:
    _serve_another_driver(platform)
    await platform.run("lookup")
    [question] = await platform.questions()
    with pytest.raises(Exception, match="the driver is out of reach"):
        await platform.answer(question, "blue")

    await platform.let_resume_lapse(question)
    await reaper.redeliver_due_continuations_once()

    assert await platform.waiting_outcomes() == [("failed", {"tai42:resume_abandoned": True})]
    assert not await platform.store.continuation_due_present(platform.redis, question)


@pytest.mark.usefixtures("no_index")
async def test_with_no_index_redis_a_sweep_finds_no_thread_held_by_a_pause() -> None:
    holds_live = live_thread_filters()[LIVE_THREAD_OWNER]
    assert await holds_live(DURABLE, None, [stored_thread_name("alice", "t")]) == set()
