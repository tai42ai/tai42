"""Whose end a model call's drive hands the platform: each run's end is shaped by that run's own output maps, once, and
delivered under that run's own id, whichever run's question was answered."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.interactions import RunTerminalFailed, SuspendedInteraction, declare_caller_ask_landing
from tai42_contract.presets import preset_output_failed_outcome
from tai42_contract.tools import TOOL_META_PAUSES

from ..._fakes.scripted_chat import ScriptedChatModel, answer
from ._another_driver import (
    DOOR_LANDS,
    NestedRun,
    a_run_of_another_driver,
    at_door,
    delivered_to,
    held_call_paused_on,
    questions_of,
    read_by,
    sent_to_doors,
)
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "access_control_off")

_NO_PROVIDER = "no provider answers"


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _answered_beside_its_holder_two_calls_deep(platform: AskingPlatform, top_map: str = "{of_top: .}") -> str:
    """A held call answered by a run nested in ``mid`` in ``top``, which waits for it beside its holder, every call with
    its own map; a person's question that ends the held call."""
    with at_door("holders"):
        held, last = await held_call_paused_on(
            platform, "caller", "user", output_map="{of_nested: .}", holders_map="{of_holding: .}"
        )
    question = await NestedRun(platform, held).start(mid_map="{of_mid: .}", top_map=top_map)
    await platform.answer(question, "yes")
    return last


def _ending(platform: AskingPlatform, top: Any) -> tuple[ScriptedChatModel, ScriptedChatModel, ScriptedChatModel]:
    """Script the held call, its holder, ``mid`` and ``top`` to end in turn, ``top`` with ``top``; the models of the
    last three."""
    platform.stores.script(answer("nested done"))
    return (
        platform.stores.script(answer("holder done")),
        platform.stores.script(answer("mid done")),
        platform.stores.script(top),
    )


_HOLDERS_END = ("holders", "succeeded", {"of_holding": "holder done"})


async def test_every_call_of_a_chain_is_read_through_its_own_map_alone(platform: AskingPlatform) -> None:
    sent = sent_to_doors(platform)
    last = await _answered_beside_its_holder_two_calls_deep(platform)
    holder, mid, top = _ending(platform, answer("top done"))

    await platform.answer(last, "round")

    assert read_by(holder) == ("success", '{"of_nested": "nested done"}')
    assert read_by(mid) == ("success", "read {'of_nested': 'nested done'}")
    assert read_by(top) == ("success", '{"of_mid": "mid done"}')
    assert sent == [_HOLDERS_END]
    assert await platform.waiting_outcomes() == [("finished", {"of_top": "top done"})]


async def test_an_outermost_call_that_asks_again_ends_through_its_own_map(platform: AskingPlatform) -> None:
    sent = sent_to_doors(platform)
    last = await _answered_beside_its_holder_two_calls_deep(platform)
    _ending(platform, step(ask_call("again")))
    await platform.answer(last, "round")
    [again] = await questions_of(platform, "again?")
    platform.stores.script(answer("top done"))

    await platform.answer(again, "yes")

    assert sent == [_HOLDERS_END]
    assert await platform.waiting_outcomes() == [("finished", {"of_top": "top done"})]


async def test_an_outermost_call_whose_map_refuses_its_end_fails_as_itself(platform: AskingPlatform) -> None:
    sent = sent_to_doors(platform)
    last = await _answered_beside_its_holder_two_calls_deep(platform, 'error("no")')
    _ending(platform, answer("top done"))

    await platform.answer(last, "round")

    refused = preset_output_failed_outcome("top", "preset 'top' output map failed")
    assert sent == [_HOLDERS_END]
    assert await platform.waiting_outcomes() == [("failed", refused)]


async def test_an_outermost_call_that_fails_leaves_the_holders_end_its_own(platform: AskingPlatform) -> None:
    sent = sent_to_doors(platform)
    last = await _answered_beside_its_holder_two_calls_deep(platform)
    _ending(platform, ConnectionError(_NO_PROVIDER))

    await platform.answer(last, "round")

    assert sent == [_HOLDERS_END]
    assert [status for status, _end in await platform.waiting_outcomes()] == ["failed"]


async def test_a_run_that_fails_with_the_end_it_waited_for_leaves_the_holders_end_its_own(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)

    async def first_deliver(chain_token: str, status: str, result: Any = None) -> Any:
        """Take the end of a chained call, and fail with it."""
        raise RunTerminalFailed({"first": "failed"}, run_delivery_id="run-of-first")

    platform.app.tools.tool(force=True, name="first_deliver", meta={TOOL_META_PAUSES: True})(first_deliver)
    with at_door("holders"):
        one, two = await held_call_paused_on(platform, "caller", "caller")
    with at_door("firsts"):
        async with a_run_of_another_driver("first"):
            await platform.resume(one, "blue")
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("holder done"))

    async with a_run_of_another_driver("second"):
        await platform.resume(two, "green")

    assert sent == [("holders", "succeeded", "holder done"), ("firsts", "failed", {"first": "failed"})]


async def _own_call_paused(platform: AskingPlatform, *asked: str) -> list[str]:
    """A saved call started at the door ``own``, its result reshaped by its map, paused on one step's questions."""
    fixed = {"tools": ["ask"], "thread": "n", "checkpoint_provider": DURABLE}
    await platform.app.preset_manager.register("own", "model_call", fixed, [], "A call.", output_map="{of_own: .}")
    platform.stores.script(step(*(ask_call(f"n{place}", to=to) for place, to in enumerate(asked, 1))))
    with at_door("own"), declare_caller_ask_landing(DOOR_LANDS):
        assert isinstance(await platform.run("own", input={"text": "go"}), SuspendedInteraction)
    return await questions_of(platform, *(f"n{place}?" for place, _to in enumerate(asked, 1)))


async def test_a_call_no_run_held_is_read_through_its_map_by_the_run_that_took_it_over(
    platform: AskingPlatform,
) -> None:
    sent_to_doors(platform)
    delivered = delivered_to(platform)
    callers, persons = await _own_call_paused(platform, "caller", "user")
    async with a_run_of_another_driver() as routing:
        await platform.resume(callers, "blue")
    platform.stores.script(answer("own done"))

    await platform.answer(persons, "round")

    assert delivered == [(routing.chain_key, "succeeded", {"of_own": "own done"})]


async def test_a_call_no_run_held_is_read_through_its_map_once_by_the_run_that_answers_it_last(
    platform: AskingPlatform,
) -> None:
    [callers] = await _own_call_paused(platform, "caller")
    platform.stores.script(answer("own done"))

    async with a_run_of_another_driver():
        outcome = await platform.resume(callers, "blue")

    assert (outcome.kind, outcome.result) == ("result", {"of_own": "own done"})


async def test_a_call_that_ends_its_own_question_is_sent_to_its_door_through_its_map_once(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    [persons] = await _own_call_paused(platform, "user")
    platform.stores.script(answer("own done"))

    await platform.answer(persons, "round")

    assert sent == [("own", "succeeded", {"of_own": "own done"})]
