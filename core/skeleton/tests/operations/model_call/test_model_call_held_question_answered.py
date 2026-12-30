"""A door that answers, and waits inline for, the question of a call another call holds: it reads what the holder comes
to, its end or its next question."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.interactions import SuspendedInteraction, declare_caller_ask_landing

from ..._fakes.scripted_chat import answer
from ._another_driver import DOOR_LANDS, at_door, held_call_paused_on, questions_of, read_by, sent_to_doors
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "access_control_off")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def test_the_door_reads_the_holders_end_as_the_holders_map_shapes_it_and_its_address_hears_nothing(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    with at_door("holders"):
        [question] = await held_call_paused_on(
            platform, "caller", output_map="{of_nested: .}", holders_map="{of_holding: .}"
        )
    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on with it"))

    outcome = await platform.resume(question, "blue")
    await platform.redeliver_due()

    assert (outcome.kind, outcome.result) == ("result", {"of_holding": "went on with it"})
    assert read_by(holder) == ("success", '{"of_nested": "nested done"}')
    assert (sent, await platform.waiting_outcomes()) == ([], [])


async def test_the_door_reads_the_question_the_holder_asks_next(platform: AskingPlatform) -> None:
    [question] = await held_call_paused_on(platform, "caller")
    platform.stores.script(answer("nested done"))
    platform.stores.script(step(ask_call("next", to="caller")))

    outcome = await platform.resume(question, "blue")

    [asked] = await questions_of(platform, "next?")
    assert (outcome.kind, [ask.id for ask in outcome.asks]) == ("asks", [asked])
    platform.stores.script(answer("went on with it"))
    assert (await platform.resume(asked, "green")).result == "went on with it"


async def test_the_door_reads_the_question_the_holder_still_waits_on_beside_the_call(platform: AskingPlatform) -> None:
    await platform.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("nested", input={"text": "ask"}), ask_call("own", to="caller")))
    platform.stores.script(step(ask_call("n1", to="caller")))
    with declare_caller_ask_landing(DOOR_LANDS):
        paused = await platform.run(
            input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested", "ask"]
        )
    assert isinstance(paused, SuspendedInteraction)
    held, own = await questions_of(platform, "n1?", "own?")
    platform.stores.script(answer("nested done"))

    outcome = await platform.resume(held, "blue")

    assert (outcome.kind, [ask.id for ask in outcome.asks]) == ("asks", [own])
    platform.stores.script(answer("went on with it"))
    assert (await platform.resume(own, "green")).result == "went on with it"
