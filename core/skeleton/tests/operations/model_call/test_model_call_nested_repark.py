"""A run nested in a paused model call that asks again: the model call is told the later deadline, and stays paused past
it."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import SuspendedInteraction
from tai42_kit.interactions.park_adoption import is_chained_park_key

from tai42_skeleton.operations.model_call import thread_store
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause import chain, persist
from tai42_skeleton.operations.model_call.pause.index import pause_index

from ..._fakes.scripted_chat import answer
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

#: Past the life every entry of the pause index has whatever its deadline, so only a moved deadline keeps it longer.
_LATER = timedelta(days=45)


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    """The platform, its model calls and their threads' store serving a wait of 90 days, and the saved call ``nested``
    that asks."""
    settings, longest = SimpleNamespace(chained_park_horizon_cap_hours=24 * 90), datetime.now(UTC) + timedelta(days=90)
    monkeypatch.setattr(persist, "model_call_settings", lambda: settings)
    monkeypatch.setattr(thread_store, "latest_park_deadline", lambda _provider: longest)
    async with asking_platform(monkeypatch, fake_redis) as started:
        await started.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
        yield started


async def _held_for(platform: AskingPlatform, thread: str) -> float:
    """The seconds the pause index still holds the one entry of ``alice``'s thread ``thread``."""
    index = pause_index()
    key = thread_key(DURABLE, stored_thread_name("alice", thread))
    [live] = await index.live_steps(key)
    barrier = await index.read_barrier(key, live)
    assert barrier is not None
    [member] = barrier.expected
    held = platform.stores.redis
    return min(await held.ttl(index.entry_key(member)), await held.ttl(index.barrier_key(key, live)))


async def _paused(platform: AskingPlatform, held: str = "nested") -> str:
    """A call on thread ``t`` paused on the nested run's first question; the question."""
    platform.stores.script(step(tool_call("nested", input={"text": "ask them"})))
    platform.stores.script(step(ask_call("n1")))
    paused = await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=[held])
    assert isinstance(paused, SuspendedInteraction)
    assert is_chained_park_key(paused.interaction_id)
    [question] = await platform.questions()
    return question


async def test_a_nested_run_that_asks_again_moves_the_call_it_is_nested_in_out_to_its_later_deadline(
    platform: AskingPlatform,
) -> None:
    question = await _paused(platform)
    assert await _held_for(platform, "t") < _LATER.total_seconds()
    platform.stores.script(step(ask_call("n2", expiry_at=datetime.now(UTC) + _LATER)))

    await platform.answer(question, "blue")

    assert await _held_for(platform, "t") >= _LATER.total_seconds()
    assert platform.tool_lines("n")[0] == '{"answer": "blue", "reply_to": null, "params": null}'
    [_first, second] = await platform.questions()
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("went on"))
    await platform.answer(second, "green")
    assert platform.tool_lines("t") == ["nested done"]
    assert await platform.waiting_outcomes() == [("finished", "went on")]


async def test_the_later_deadline_reaches_every_call_the_nested_run_is_held_under(platform: AskingPlatform) -> None:
    await platform.saved_call("middle", tools=["nested"], thread="m", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("middle", input={"text": "go on"})))
    question = await _paused(platform, "middle")
    platform.stores.script(step(ask_call("n2", expiry_at=datetime.now(UTC) + _LATER)))

    await platform.answer(question, "blue")

    assert await _held_for(platform, "m") >= _LATER.total_seconds()
    assert await _held_for(platform, "t") >= _LATER.total_seconds()


async def test_a_nested_run_that_asks_for_the_first_time_tells_the_call_it_is_nested_in_nothing(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[Any] = []

    async def _extended(*given: Any) -> dict[str, Any]:
        told.append(given)
        return {"status": "extended"}

    monkeypatch.setattr(chain, "_extend_horizon", _extended)
    question = await _paused(platform)
    assert told == []
    platform.stores.script(step(ask_call("n2")))
    await platform.answer(question, "blue")
    assert len(told) == 1
