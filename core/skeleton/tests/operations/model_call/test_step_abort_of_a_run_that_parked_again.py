"""A step's abort a live drive turned away, redelivered after the run asked again and parked on the new question:
the new step ends and its question is withdrawn, as if the run had been parked there when the abort came."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    SuspendedInteraction,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_kit.interactions.park_index import ReplacedStep

from tai42_skeleton.interactions import kill as kill_module

from ._another_driver import driver_of
from ._asking_platform import AskingPlatform, asking_platform, its_run

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _asked(text: str) -> str:
    """A person asked ``text`` by a run of the driver ``other``; the question's id."""
    token = set_resume_continuation_tool(driver_of("other").continuation_tool)
    try:
        with its_run():
            asked = await tai42_app.interactions.ask(
                text, mode="async", expiry_at=datetime.now(UTC) + timedelta(hours=1)
            )
    finally:
        reset_resume_continuation_tool(token)
    assert isinstance(asked, SuspendedInteraction)
    return asked.interaction_id


async def test_a_redelivered_step_abort_withdraws_the_question_the_run_parked_on_since(
    platform: AskingPlatform,
) -> None:
    other = driver_of("other")
    first = await _asked("first?")
    await other.park(first)
    async with other.index.claim(first, first) as lease:
        await tai42_app.interactions.abort_parked_step(first, reason="aborted")
        again = await _asked("again?")
        barrier = await other.index.read_barrier(first, first)
        assert barrier is not None
        await other.index.persist(
            thread_id=first,
            step=again,
            entries={again: {"run": first}},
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
    due = await platform.store.read_kill_due(platform.redis, first)
    assert due is not None

    assert not await kill_module.redeliver_kill(platform.store, due)

    record = await other.index.read_resolution(first, again)
    assert record is not None
    assert record.resolution == "aborted"
    assert other.ended == [(first, "aborted")]
    assert await platform.standing() == []
    assert await platform.store.read_kill_due(platform.redis, first) is None
    assert await platform.store.read_kill_due(platform.redis, again) is None
