"""A paused call's step ended by the model call itself leaves the runs it waited on; one nobody waits on now ends."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    SuspendedInteraction,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.interactions.park_adoption import new_chained_park_key
from tai42_kit.interactions.park_index import DriveLease, ParkIndex, ReplacedStep
from tai42_kit.interactions.park_wait import bound_waiter
from tai42_kit.time_testing import poll_until

from tai42_skeleton.interactions import kill as kill_module
from tai42_skeleton.operations.model_call.pause import takedown, thread_wait
from tai42_skeleton.operations.model_call.pause.index import pause_index

from ..._fakes.scripted_chat import answer
from ._another_driver import driver_of
from ._asking_platform import AskingPlatform, asking_platform, step, tool_call
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


def _serve_a_run_of_another_driver(platform: AskingPlatform, *, asks: bool) -> list[str]:
    """Serve ``other``: a run of the driver ``other``, the call its waiter, that parks on a person's question ``b?``
    where it ``asks``, else on a call it makes in turn; what it parks on, once it does."""
    parked: list[str] = []

    @platform.app.tools.tool(force=True, name="other", meta={TOOL_META_PAUSES: True})
    async def other() -> Any:
        """Park on what the run waits for."""
        waits_on = await _asked() if asks else new_chained_park_key()
        parked.append(waits_on)
        await driver_of("other").park(waits_on, waiter=await bound_waiter(None))
        return SuspendedInteraction(interaction_id=waits_on, expiry_at=None, interaction_ids=[waits_on])

    return parked


async def _asked() -> str:
    token = set_resume_continuation_tool(driver_of("other").continuation_tool)
    try:
        asked = await tai42_app.interactions.ask("b?", mode="async", expiry_at=datetime.now(UTC) + timedelta(hours=1))
    finally:
        reset_resume_continuation_tool(token)
    assert isinstance(asked, SuspendedInteraction)
    return asked.interaction_id


async def _paused_on_the_other_run(platform: AskingPlatform) -> None:
    """A call on ``t`` paused on its call of ``other``."""
    platform.stores.script(step(tool_call("other")))
    paused = await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["other"])
    assert isinstance(paused, SuspendedInteraction)


def _the_platform_holds_nothing_of_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform no longer holds a question or a park of the paused call's run."""

    async def _nothing_pending(_run_delivery_id: str, **_cause: Any) -> bool:
        return False

    async def _no_parks(_run_delivery_id: str) -> list[str]:
        return []

    monkeypatch.setattr(thread_wait, "kill_run_if_pending", _nothing_pending)
    monkeypatch.setattr(thread_wait, "open_run_parks", _no_parks)


async def _listing_the_call_alone(waits_on: str) -> None:
    """The other run's step, parked on ``waits_on``, lists the call alone as its waiter."""
    waited = await driver_of("other").index.read_barrier(waits_on, waits_on)
    assert waited is not None
    assert waited.under is not None
    assert [waiter.chain_key for waiter in waited.waiters] == [waited.under]


@pytest.mark.parametrize("asks", [True, False], ids=["asking", "on-a-call-alone"])
async def test_a_step_a_later_call_ends_unheld_leaves_the_run_it_waited_on_which_nobody_else_waits_on(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, asks: bool
) -> None:
    parked = _serve_a_run_of_another_driver(platform, asks=asks)
    await _paused_on_the_other_run(platform)
    [waits_on] = parked
    await _listing_the_call_alone(waits_on)
    _the_platform_holds_nothing_of_the_run(monkeypatch)
    platform.stores.script(answer("went on"))

    assert await platform.run(input={"text": "again"}, thread="t", checkpoint_provider=DURABLE) == "went on"

    assert await platform.live_steps("t") == []
    assert driver_of("other").ended == [(waits_on, thread_wait.UNHELD_STEP_CAUSE)]


async def test_a_later_call_reads_the_step_again_while_the_run_it_alone_waited_on_is_driven(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    parked = _serve_a_run_of_another_driver(platform, asks=False)
    await _paused_on_the_other_run(platform)
    [waits_on] = parked
    _the_platform_holds_nothing_of_the_run(monkeypatch)
    monkeypatch.setattr(thread_wait, "_READ_INTERVAL_SECONDS", 0.01)
    platform.stores.script(answer("went on"))
    driver = driver_of("other")

    async with driver.index.claim(waits_on, waits_on):
        later = asyncio.create_task(platform.run(input={"text": "again"}, thread="t", checkpoint_provider=DURABLE))
        await poll_until(lambda: bool(driver.asked_to_abort))
        assert not later.done()
        assert await platform.live_steps("t") != []

    assert await later == "went on"
    assert await platform.live_steps("t") == []
    assert driver.ended == [(waits_on, thread_wait.UNHELD_STEP_CAUSE)]


@pytest.mark.parametrize("asks", [True, False], ids=["asking", "on-a-call-alone"])
async def test_a_step_its_call_left_as_it_ended_leaves_the_run_it_waited_on_which_nobody_else_waits_on(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, asks: bool
) -> None:
    parked = _serve_a_run_of_another_driver(platform, asks=asks)
    persist = ParkIndex.persist
    written: list[str] = []

    async def _the_call_ends_once_written(self: ParkIndex, **step: Any) -> None:
        await persist(self, **step)
        written.append(step["thread_id"])
        if len(written) == 2:
            raise ConnectionError("the call ended as its pause was written")

    monkeypatch.setattr(ParkIndex, "persist", _the_call_ends_once_written)

    with pytest.raises(ConnectionError):
        await _paused_on_the_other_run(platform)

    [waits_on] = parked
    assert await platform.live_steps("t") == []
    assert driver_of("other").ended == [(waits_on, takedown.LEFT_STEP_CAUSE)]
    assert await platform.standing() == []


async def _parked_again(index: ParkIndex, lease: DriveLease, waits_on: str) -> None:
    """The run of ``other`` driven under ``lease`` parks again, on a call it makes in turn."""
    barrier = await index.read_barrier(waits_on, waits_on)
    assert barrier is not None
    again = new_chained_park_key()
    await index.persist(
        thread_id=waits_on,
        step=again,
        entries={again: {"run": waits_on}},
        expected={again: None},
        deadlines={again: None},
        entry_ttl={again: 1000},
        barrier_ttl=2000,
        replaces=ReplacedStep(
            lease,
            list(barrier.expected),
            SuspendedInteraction(interaction_id=again, expiry_at=None, interaction_ids=[again]),
        ),
    )


@pytest.mark.parametrize("parks_again", [False, True], ids=["drive-lets-go", "drive-parks-again"])
@pytest.mark.parametrize("named", [True, False], ids=["named-thread", "minted-thread"])
async def test_a_step_its_call_left_beside_the_driven_run_it_alone_waited_on_ends_that_run_by_its_abort_record(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, named: bool, parks_again: bool
) -> None:
    parked = _serve_a_run_of_another_driver(platform, asks=False)
    driver = driver_of("other")
    persist = ParkIndex.persist
    written: list[str] = []
    drive = AsyncExitStack()
    leases: list[DriveLease] = []

    async def _the_call_ends_once_written_while_the_run_is_driven(self: ParkIndex, **step: Any) -> None:
        await persist(self, **step)
        written.append(step["thread_id"])
        if len(written) == 2:
            leases.append(await drive.enter_async_context(driver.index.claim(parked[0], parked[0])))
            raise ConnectionError("the call ended as its pause was written")

    monkeypatch.setattr(ParkIndex, "persist", _the_call_ends_once_written_while_the_run_is_driven)
    platform.stores.script(step(tool_call("other")))
    thread = {"thread": "t", "checkpoint_provider": DURABLE} if named else {}

    async with drive:
        with pytest.raises(ConnectionError):
            await platform.run(input={"text": "go"}, tools=["other"], **thread)
        [waits_on] = parked
        waited = await driver.index.read_barrier(waits_on, waits_on)
        assert waited is not None
        assert waited.under is not None
        assert waited.waiters == ()
        assert driver.asked_to_abort != []
        assert driver.ended == []
        if parks_again:
            await _parked_again(driver.index, leases[0], waits_on)

    due = await platform.store.read_kill_due(platform.redis, waited.under)
    assert due is not None

    assert not await kill_module.redeliver_kill(platform.store, due)

    assert driver.ended == [(waits_on, takedown.LEFT_STEP_CAUSE)]
    assert await pause_index().live_steps(written[1]) == []
    assert await platform.store.read_kill_due(platform.redis, waited.under) is None
