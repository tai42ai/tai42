"""The turns of one open form: one act at a time, in the order they arrived, a dead worker's turn lapsing."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.channels import Correlation
from tai42_kit.time_testing import in_virtual_time

from tai42_channel_slack import view_lock
from tai42_channel_slack.correlation import QuestionRecord, ViewRecord, open_view, reserve_question
from tai42_channel_slack.view_lock import LEASE_SECONDS, ViewTurnLostError, arrive, held

pytestmark = pytest.mark.usefixtures("slack_env", "fake_redis")


@in_virtual_time
async def test_acts_run_one_at_a_time_in_the_order_they_arrived() -> None:
    turns = [await arrive("V1") for _ in range(3)]
    ran: list[str] = []

    async def act(name: str, turn: view_lock.ViewTurn, seconds: float) -> None:
        async with held(turn):
            ran.append(f"{name} starts")
            await asyncio.sleep(seconds)
            ran.append(f"{name} ends")

    # The later arrivals ask first.
    await asyncio.gather(act("third", turns[2], 0), act("second", turns[1], 1), act("first", turns[0], 2))

    assert ran == ["first starts", "first ends", "second starts", "second ends", "third starts", "third ends"]


async def test_a_turn_is_free_only_where_no_act_stands_before_it():
    first = await arrive("V1")
    second = await arrive("V1")
    other = await arrive("V2")
    assert (first.free, second.free, other.free) == (True, False, True)

    async with held(first):
        pass
    async with held(second):
        pass

    assert (await arrive("V1")).free


async def test_a_turn_is_left_when_its_act_raises():
    turn = await arrive("V1")

    with pytest.raises(RuntimeError, match="the paint failed"):
        async with held(turn):
            raise RuntimeError("the paint failed")

    assert (await arrive("V1")).free


@in_virtual_time
async def test_a_cancelled_wait_leaves_its_turn() -> None:
    first, second, third = [await arrive("V1") for _ in range(3)]

    async def wait() -> None:
        async with held(second):
            raise AssertionError("its turn never comes")

    async with held(first):
        waiting = asyncio.create_task(wait())
        await asyncio.sleep(1)
        waiting.cancel()
        await asyncio.wait((waiting,))

    async with asyncio.timeout(1), held(third):
        pass


@in_virtual_time
async def test_the_turn_of_a_worker_that_died_lapses_and_the_next_act_runs() -> None:
    loop = asyncio.get_running_loop()
    await arrive("V1")
    began = loop.time()
    turn = await arrive("V1")

    async with held(turn):
        waited = loop.time() - began

    assert LEASE_SECONDS - 1 < waited < LEASE_SECONDS + 1


@in_virtual_time
async def test_a_turn_outlasts_its_lease_while_its_act_runs() -> None:
    first, second = await arrive("V1"), await arrive("V1")
    ended: list[str] = []

    async def act(name: str, turn: view_lock.ViewTurn, seconds: float) -> None:
        async with held(turn):
            await asyncio.sleep(seconds)
            ended.append(name)

    await asyncio.gather(act("second", second, 0), act("first", first, LEASE_SECONDS * 3))

    assert ended == ["first", "second"]


@in_virtual_time
async def test_an_act_that_comes_after_its_turn_lapsed_does_not_run() -> None:
    late = await arrive("V1")
    await asyncio.sleep(LEASE_SECONDS + 1)
    async with held(await arrive("V1")):
        with pytest.raises(ViewTurnLostError):
            async with held(late):
                raise AssertionError("it runs beside the act that holds the turn")


def test_a_turn_lost_while_its_act_ran_is_told(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def unreachable(turn: view_lock.ViewTurn) -> bool:
        raise ConnectionError("the store is down")

    async def act(turn: view_lock.ViewTurn) -> None:
        async with held(turn):
            monkeypatch.setattr(view_lock, "_renew", unreachable)
            await asyncio.sleep(LEASE_SECONDS + 1)
            assert (await arrive("V1")).free

    @in_virtual_time
    async def scenario() -> None:
        turn = await arrive("V1")
        with pytest.raises(ViewTurnLostError):
            await act(turn)

    with caplog.at_level(logging.WARNING, logger="tai42_channel_slack.view_lock"):
        scenario()

    assert "was not renewed" in caplog.text


async def test_a_turn_carries_the_paints_its_act_arrived_after():
    deadline = datetime.now(UTC) + timedelta(minutes=5)
    question = QuestionRecord(
        interaction_id="int-1",
        question="q",
        schema={},
        pages=None,
        reactions=None,
        wording=None,
        values={},
        options={},
        display={},
        time_zone=None,
        timeout_at=deadline,
        conversation=None,
        thread_key=None,
    )
    await reserve_question(question, Correlation(callback_url="c", interaction_id="int-1", ttl_deadline=deadline))
    await open_view(
        ViewRecord(
            view_id="V1",
            workspace_id="T0WORKSPACE",
            interaction_id="int-1",
            stage="fields",
            values={},
            options={},
            display={},
            lines=(),
            counts={},
            time_zone=None,
            paints=4,
        )
    )

    assert (await arrive("V1")).paints == 4
    assert (await arrive("V-gone")).paints == 0
