"""A paused run taken down after its thread was deleted: the kill the platform delivers again ends the step and writes
nothing into the thread, over the platform's own record of the kill."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.interactions import SuspendedInteraction

from tai42_skeleton.interactions import kill
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.thread_store import delete_call_thread, target_thread

from ..._fakes.scripted_chat import answer
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT", DURABLE)
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def test_a_kill_delivered_again_ends_the_step_and_writes_no_thread(platform: AskingPlatform) -> None:
    thread = await target_thread("model_call", "alice", "t")
    assert thread.provider == DURABLE
    platform.stores.script(step(ask_call("c1")))
    paused = await platform.run(input={"text": "ask me"}, thread="t", tools=["ask"])
    assert isinstance(paused, SuspendedInteraction)
    [paused_step] = await pause_index().live_steps(thread.pause_key)
    async with pause_index().claim(thread.pause_key, paused_step):
        await platform.cancel(paused.interaction_id)
        await delete_call_thread(thread)
        assert await pause_index().live_steps(thread.pause_key) == [paused_step]
    owed = await platform.store.read_kill_due(platform.redis, paused.interaction_id)
    assert owed is not None

    await kill.redeliver_kill(platform.store, owed)

    assert await pause_index().live_steps(thread.pause_key) == []
    assert await platform.store.read_kill_due(platform.redis, paused.interaction_id) is None
    assert list(platform.stores.savers[DURABLE].list(None)) == []

    model = platform.stores.script(answer("a new conversation"))
    await platform.run(input={"text": "hello"}, thread="t")
    assert [message.type for message in model.sent[0]] == ["human"]
