"""A session removed with its owner's account, by its holder, on a REAL Postgres and Redis."""

from __future__ import annotations

import asyncio

import pytest
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until

from tai42_skeleton.operations.sessions import close_session
from tai42_skeleton.sessions.actor import endings
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.actor.running_holders import held_here
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.expire_now import expire_session_now
from tai42_skeleton.sessions.ownership import session_registration
from tai42_skeleton.sessions.store import read_record

from .conftest import SessionWorld, commands_taken_and_done, moment_past, walked

pytestmark = pytest.mark.integration


async def _removed_with_its_owner(session_id: str) -> None:
    """Remove ``session_id``, as the end of the owner's account does, and serve it."""
    record = await read_record(session_id)
    assert record is not None
    remove_with_owner = session_registration().remove_with_owner
    assert remove_with_owner is not None
    assert await remove_with_owner(record.owner, [session_id]) == [session_id]
    await hold_and_serve(session_id)


async def test_a_session_active_a_moment_ago_is_removed_at_once_with_its_disks(world: SessionWorld) -> None:
    session_id = await world.opened_with_a_turn()

    await _removed_with_its_owner(session_id)

    await world.until_removed(session_id)
    assert session_id in world.sandbox.destroyed


async def test_a_session_whose_turn_runs_is_expired_then_removed(world: SessionWorld) -> None:
    session_id = await world.opened()
    await world.turn_held(session_id, "first")

    await _removed_with_its_owner(session_id)

    await world.until_removed(session_id)
    assert session_id in world.sandbox.destroyed


async def test_a_session_already_expired_is_removed_before_its_retention(world: SessionWorld) -> None:
    session_id = await world.opened_with_a_turn()
    assert await expire_session_now(session_id, "account_ended")
    await hold_and_serve(session_id)
    await world.until_event(session_id, "session.expired")

    await _removed_with_its_owner(session_id)

    await world.until_removed(session_id)


async def test_a_session_whose_expiry_failed_stays_due_and_the_walk_removes_it(world: SessionWorld) -> None:
    session_id = await world.opened_with_a_turn()
    sleep_session = world.sandbox.sleep_session

    async def failing_sleep(sandbox_session_id: str) -> None:
        raise RuntimeError("provider down")

    world.sandbox.sleep_session = failing_sleep  # type: ignore[method-assign]
    await _removed_with_its_owner(session_id)

    async def remove_left() -> bool:
        return await commands_taken_and_done(session_id, "remove") == [(True, True)] and held_here(session_id) is None

    await poll_until(remove_left)
    world.sandbox.sleep_session = sleep_session  # type: ignore[method-assign]
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    await moment_past(session_id, "idle")
    await walked(session_id)

    await world.until_removed(session_id)


async def test_a_session_closing_as_its_owner_is_removed_is_not_kept_for_its_retention(world: SessionWorld) -> None:
    session_id = await world.opened_with_a_turn()
    end_compute = endings.end_compute
    ending, ended = asyncio.Event(), asyncio.Event()

    async def held_open(held: HeldSession, *, remove_disks: bool) -> None:
        ending.set()
        await asyncio.wait_for(ended.wait(), WAIT_TIMEOUT_S)
        await end_compute(held, remove_disks=remove_disks)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(endings, "end_compute", held_open)
        await close_session(session_id)
        await asyncio.wait_for(ending.wait(), WAIT_TIMEOUT_S)
        await _removed_with_its_owner(session_id)
        ended.set()
        await world.until_removed(session_id)
