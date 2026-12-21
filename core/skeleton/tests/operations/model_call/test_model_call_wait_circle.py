"""A run nested in a call that answers a question of the step waiting for it: each would wait for the other alone, so
the answerer is refused at once and the step goes on."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    ResumeItem,
    SuspendedInteraction,
    declare_caller_ask_landing,
    reset_resumed_lineage,
    set_resumed_lineage,
)
from tai42_contract.tools import TOOL_META_PAUSES, RunDelivery, run_delivery
from tai42_kit.interactions.park_adoption import is_chained_park_key
from tai42_kit.interactions.park_index import WaitCycleError

from tai42_skeleton.interactions.visit import visit

from ..._fakes.scripted_chat import answer
from ._another_driver import DOOR_LANDS, a_run_of_another_driver, questions_of
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _waiting_on_both(platform: AskingPlatform, *tools: str) -> tuple[str, str, str]:
    """A call on ``t`` paused on a question of its own and on a call nested in it, paused on one; the two questions, and
    the key of the nested call."""
    await platform.saved_call("nested", tools=["ask", *tools], thread="n", checkpoint_provider=DURABLE)
    nested = tool_call("nested", "c2", input={"text": "ask"})
    platform.stores.script(step(ask_call("own", to="caller"), nested))
    platform.stores.script(step(ask_call("n1")))
    with declare_caller_ask_landing(DOOR_LANDS):
        paused = await platform.run(
            input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested", "ask"]
        )
    assert isinstance(paused, SuspendedInteraction)
    [key] = [each for each in paused.interaction_ids if is_chained_park_key(each)]
    own, theirs = await questions_of(platform, "own?", "n1?")
    return own, theirs, key


async def test_a_nested_run_that_answers_the_step_waiting_for_it_is_refused_and_both_go_on(
    platform: AskingPlatform,
) -> None:
    asked: list[str] = []

    @platform.app.tools.tool(force=True, name="answers", meta={TOOL_META_PAUSES: True})
    async def answers() -> Any:
        """Answer the question of the call this one is nested in, and wait for that call."""
        outcome = await visit(
            target_name="model_call", cancel=[], resume=[ResumeItem(id=asked[0], payload="blue")], start=None, extras={}
        )
        return outcome.suspended

    own, theirs, key = await _waiting_on_both(platform, "answers")
    asked.append(own)
    platform.stores.script(step(tool_call("answers", "c5")), answer("could not answer"))

    await platform.answer(theirs, "go")

    [refused] = platform.tool_lines("n")[1:]
    assert key in refused
    assert await platform.live_steps("n") == []

    platform.stores.script(answer("went on"))
    await platform.redeliver_due()
    assert platform.tool_lines("t")[1] == "could not answer"
    assert await platform.waiting_outcomes() == [("finished", "went on")]


@contextlib.contextmanager
def _nested_in(chain_key: str) -> Iterator[None]:
    token = set_resumed_lineage((chain_key,))
    try:
        yield
    finally:
        reset_resumed_lineage(token)


async def test_an_answerer_refused_leaves_no_door_and_nothing_of_its_run_to_kill(platform: AskingPlatform) -> None:
    own, _theirs, key = await _waiting_on_both(platform)

    with run_delivery(RunDelivery("rd-answerer", None)), _nested_in(key):
        async with a_run_of_another_driver(parked=False) as routing:
            with pytest.raises(WaitCycleError):
                await platform.resume(own, "blue")

    assert await platform.store.read_waiter_door(platform.redis, routing.chain_key) is None
    assert await platform.store.run_members(platform.redis, "rd-answerer") == []
    assert not await tai42_app.interactions.kill_run_if_pending("rd-answerer", reason="stop")
