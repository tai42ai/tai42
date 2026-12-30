"""A model call waiting on a nested run on a live Redis, whose keys expire by themselves: the call is still there for
the nested run's end after the life its thread had when it paused."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.interactions import SuspendedInteraction
from tai42_kit.llm.checkpoint import keep_checkpoint_thread
from tai42_kit.llm.checkpoint.checkpoint_registry import checkpoint_registry
from tai42_kit.llm.checkpoint.redis_thread_name import encode_thread_name
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.operations.model_call import thread_store
from tai42_skeleton.operations.model_call.names import stored_thread_name

from ..._env_gated_tiers import real_pg_given, require_real_redis
from ..._fakes.scripted_chat import answer
from ..._platform_chains import apply_platform_chains
from ._asking_platform import ask_call, asking_platform, step, tool_call
from ._rig import DURABLE

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("preset_use_admitted", "access_control_off")]

_LEFT_SECONDS = 4


async def test_a_call_outlives_the_life_its_thread_had_when_the_nested_run_asks_again(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any
) -> None:
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT", DURABLE)
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_CONN_STRING", require_real_redis("the checkpoint store's key expiry"))
    reset_all_settings()
    if real_pg_given():
        # The platform's start reads its tables wherever a database is configured.
        await apply_platform_chains()
    registry = checkpoint_registry()
    try:
        async with asking_platform(monkeypatch, fake_redis) as platform:
            monkeypatch.setattr(thread_store, "checkpoint_registry", checkpoint_registry)
            monkeypatch.setattr(thread_store, "keep_checkpoint_thread", keep_checkpoint_thread)
            await platform.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
            platform.stores.script(step(tool_call("nested", input={"text": "ask them"})))
            platform.stores.script(step(ask_call("n1")))
            paused = await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested"])
            assert isinstance(paused, SuspendedInteraction)
            [first] = await platform.questions()
            store = thread_store.llm_provider_settings()
            client = (await registry.resource(DURABLE, store.checkpoint_conn_string)).handle.client
            in_keys = encode_thread_name(stored_thread_name("alice", "t"))
            waiting = [key async for key in client.scan_iter(match=f"*{in_keys}*", count=5000)]
            assert waiting
            for key in waiting:
                await client.expire(key, _LEFT_SECONDS)

            platform.stores.script(step(ask_call("n2", expiry_at=datetime.now(UTC) + timedelta(days=5))))
            await platform.answer(first, "blue")
            await asyncio.sleep(_LEFT_SECONDS + 0.5)

            [_first, second] = await platform.questions()
            platform.stores.script(answer("nested done"))
            platform.stores.script(answer("went on"))
            await platform.answer(second, "green")
            assert await platform.waiting_outcomes() == [("finished", "went on")]
            for thread in ("t", "n"):
                saver = await thread_store.thread_saver(DURABLE)
                await saver.adelete_thread(stored_thread_name("alice", thread))
    finally:
        await registry.close_all()
        monkeypatch.undo()
        reset_all_settings()
