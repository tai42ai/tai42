"""A REAL Postgres exercise of two acts on one record, or an act and an end, interleaved.

The first act is held at a point after it read what it acts on; the second is run until it has
finished or waits on a lock; then the first goes on. Each act decides on the record as the act
before it left it, and every principal a record is taken from is told.

It is OPT-IN: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Without the opt-in the tests SKIP VISIBLY.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tests._store_sql import execute_store_sql

from tai42_skeleton.access_control import roles
from tai42_skeleton.ownership import end_steps, team_thing_transfer, team_things
from tai42_skeleton.ownership.completer import complete_once
from tai42_skeleton.ownership.team_thing_refusals import TeamThingOutOfReachError
from tai42_skeleton.ownership.team_thing_transfer import transfer_team_thing

from ._acts_world import ActsWorld, acting_as, acts_world, column, gadget, link

pytestmark = pytest.mark.integration

__all__ = ["acts_world"]

_WAITING_ON_A_LOCK = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"


class Held:
    """The first call of a wrapped function held until :meth:`release`; every later call goes straight through."""

    def __init__(self, wrapped: Callable[..., Awaitable[Any]]) -> None:
        self._wrapped = wrapped
        self.reached = asyncio.Event()
        self._go = asyncio.Event()

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if not self.reached.is_set():
            self.reached.set()
            await self._go.wait()
        return await self._wrapped(*args, **kwargs)

    def release(self) -> None:
        self._go.set()


async def _until_finished_or_waiting(task: asyncio.Task[Any]) -> None:
    for _ in range(500):
        if task.done() or await column(_WAITING_ON_A_LOCK):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the second act neither finished nor waited on a lock")


async def _interleave(held: Held, first: Awaitable[Any], second: Callable[[], Awaitable[Any]]) -> tuple[Any, Any]:
    """Run ``first`` up to ``held``, ``second`` until it finished or waits, then both to their end."""
    first_task = asyncio.ensure_future(first)
    await asyncio.wait_for(held.reached.wait(), 10)
    second_task = asyncio.ensure_future(second())
    await _until_finished_or_waiting(second_task)
    held.release()
    results = await asyncio.gather(first_task, second_task, return_exceptions=True)
    return results[0], results[1]


@pytest.fixture
def receivers(monkeypatch: pytest.MonkeyPatch, acts_world: ActsWorld) -> ActsWorld:
    """Every human principal of the world is a person's; the service principal is no one's."""
    from tai42_skeleton.access_control.settings import AccessControlSettings
    from tai42_skeleton.operations.limits.person import Person

    async def person_of(principal: str) -> Person:
        key = None if principal == acts_world.service else principal
        return Person(key=key, principal_ids=(principal,))

    monkeypatch.setattr(team_things, "person_of_principal", person_of)
    monkeypatch.setattr(team_things, "access_control_settings", lambda: AccessControlSettings(enable=True))
    return acts_world


def _held_receiver(monkeypatch: pytest.MonkeyPatch) -> Held:
    held = Held(team_thing_transfer.transfer_receiver)
    monkeypatch.setattr(team_thing_transfer, "transfer_receiver", held)
    return held


async def test_two_transfers_of_one_record_each_tell_whom_they_took_it_from(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    held = _held_receiver(monkeypatch)

    first, second = await _interleave(
        held,
        transfer_team_thing(world.admin, "gadgets", "g-private", world.second_admin),
        lambda: transfer_team_thing(world.admin, "gadgets", "g-private", None),
    )

    assert not isinstance(first, BaseException), first
    assert not isinstance(second, BaseException), second
    assert world.gadgets.records["g-private"].owner == world.admin
    assert len(world.told_to(world.maker)) == 1
    assert len(world.told_to(world.second_admin)) == 1


async def test_a_transfer_and_the_end_of_the_owner_tell_whom_the_record_was_taken_from(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    held = _held_receiver(monkeypatch)

    async def end_the_maker() -> None:
        with acting_as(world.second_admin):
            await roles.set_principal_disabled(world.maker, True)

    transferred, ended = await _interleave(
        held, transfer_team_thing(world.admin, "gadgets", "g-private", None), end_the_maker
    )

    assert not isinstance(transferred, BaseException), transferred
    assert not isinstance(ended, BaseException), ended
    assert world.gadgets.records["g-private"].owner == world.admin
    assert await column("SELECT former_owner FROM owner_transfers WHERE name = 'g-private'") == world.maker
    assert world.told_to(world.second_admin) == []


async def test_a_transfer_and_an_end_s_pass_move_one_record_once(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.links.records["c-down"] = link(world.maker)
    world.failing.add("c-down")
    with acting_as(world.second_admin), pytest.raises(RuntimeError, match="vendor down"):
        await roles.set_principal_disabled(world.maker, True)
    world.failing.clear()
    await execute_store_sql(
        "UPDATE principal_ends SET lease_until = now() - interval '1 second' WHERE principal = %s", (world.maker,)
    )
    held = _held_receiver(monkeypatch)

    transferred, completed = await _interleave(
        held, transfer_team_thing(world.admin, "gadgets", "g-private", None), complete_once
    )

    assert not isinstance(transferred, BaseException), transferred
    assert not isinstance(completed, BaseException), completed
    assert world.gadgets.records["g-private"].owner == world.admin
    assert await column("SELECT former_owner FROM owner_transfers WHERE name = 'g-private'") == world.maker
    assert world.told_to(world.second_admin) == ["Max's account was disabled. Revoked: 1 connections (c-down)."]


async def test_a_disable_after_a_transfer_to_the_caller_is_the_caller_s_own_record_out_of_reach(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    held = _held_receiver(monkeypatch)

    transferred, disabled = await _interleave(
        held,
        transfer_team_thing(world.admin, "gadgets", "g-private", None),
        lambda: team_things.disable_team_thing(world.admin, "gadgets", "g-private"),
    )

    assert not isinstance(transferred, BaseException), transferred
    assert isinstance(disabled, TeamThingOutOfReachError)
    record = world.gadgets.records["g-private"]
    assert (record.owner, record.enabled) == (world.admin, True)


async def test_an_administrator_s_tell_lands_on_the_record_naming_the_administrator_told(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    held = Held(end_steps.tell_administrator)
    monkeypatch.setattr(end_steps, "tell_administrator", held)

    async def end_the_maker() -> None:
        with acting_as(world.admin):
            await roles.set_principal_disabled(world.maker, True)

    async def remove_the_administrator() -> None:
        with acting_as(world.second_admin):
            await roles.delete_principal(world.admin)

    ended, removed = await _interleave(held, end_the_maker(), remove_the_administrator)

    assert not isinstance(ended, BaseException), ended
    assert not isinstance(removed, BaseException), removed
    told = "SELECT administrator FROM principal_ends WHERE principal = %s AND administrator_told_at IS NOT NULL"
    assert await column(told, world.maker) == world.admin
    assert world.told_to(world.admin) == ["Max's account was disabled. Passed to you: 1 gadgets (g-private)."]
