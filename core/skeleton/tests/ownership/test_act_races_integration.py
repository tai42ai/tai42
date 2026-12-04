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

from tai42_skeleton.access_control import roles
from tai42_skeleton.ownership import end_steps, team_thing_transfer, team_things
from tai42_skeleton.ownership.completer import complete_once
from tai42_skeleton.ownership.team_thing_refusals import TeamThingOutOfReachError
from tai42_skeleton.ownership.team_thing_transfer import transfer_team_thing

from ._acts_world import ActsWorld, acting_as, acts_world, column, gadget, lapse_ends, link
from ._held import Held, lost_at

pytestmark = pytest.mark.integration

__all__ = ["acts_world"]

_WAITING_ON_A_LOCK = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"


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
    await lapse_ends(world.maker)
    held = _held_receiver(monkeypatch)

    transferred, completed = await _interleave(
        held, transfer_team_thing(world.admin, "gadgets", "g-private", None), complete_once
    )

    assert not isinstance(transferred, BaseException), transferred
    assert not isinstance(completed, BaseException), completed
    assert world.gadgets.records["g-private"].owner == world.admin
    assert await column("SELECT former_owner FROM owner_transfers WHERE name = 'g-private'") == world.maker
    assert world.told_to(world.second_admin) == ["Max's account was disabled. Revoked: 1 connections (c-down)."]


async def test_a_transfer_of_a_removed_owner_s_record_before_the_removal_s_pass_names_the_owner_off_its_end(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.links.records["c-down"] = link(world.maker)
    world.failing.add("c-down")
    with acting_as(world.second_admin), pytest.raises(RuntimeError, match="vendor down"):
        await roles.delete_principal(world.maker)
    world.failing.clear()
    await lapse_ends(world.maker)
    held = _held_receiver(monkeypatch)

    transferred, completed = await _interleave(
        held, transfer_team_thing(world.admin, "gadgets", "g-private", None), complete_once
    )

    assert not isinstance(transferred, BaseException), transferred
    assert not isinstance(completed, BaseException), completed
    assert world.gadgets.records["g-private"].owner == world.admin
    former = (
        "SELECT concat_ws('/', former_owner, former_owner_name, former_owner_kind) FROM owner_transfers WHERE name = %s"
    )
    ended = "SELECT concat_ws('/', principal, principal_name, principal_kind) FROM principal_ends WHERE principal = %s"
    assert await column(former, "g-private") == await column(ended, world.maker) == f"{world.maker}/Max/human"
    (told,) = world.told_to(world.maker)
    assert told.startswith("Ada transferred your gadget g-private to Ada at ")
    assert world.told_to(world.second_admin) == [
        "Max's account was removed. Revoked: 1 connections (c-down). Removed with the account: 1 connections (c-down)."
    ]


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


async def test_an_end_s_worker_whose_hold_lapsed_writes_nothing_after_the_completer_finished_it(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    held = Held(end_steps.lock_owned_records)
    monkeypatch.setattr(end_steps, "lock_owned_records", held)
    passes: list[tuple[str, bool]] = []
    write_step_on = end_steps.write_step_on

    async def recorded(conn: Any, row: Any, holder: str, *, done: bool) -> bool:
        wrote = await write_step_on(conn, row, holder, done=done)
        if done:
            passes.append((holder, wrote))
        return wrote

    monkeypatch.setattr(end_steps, "write_step_on", recorded)

    async def end_the_maker() -> None:
        with acting_as(world.admin):
            await roles.set_principal_disabled(world.maker, True)

    async def complete_after_the_lapse() -> None:
        await lapse_ends(world.maker)
        await complete_once()

    ended, completed = await _interleave(held, end_the_maker(), complete_after_the_lapse)

    assert not isinstance(ended, BaseException), ended
    assert not isinstance(completed, BaseException), completed
    (completer, completer_wrote), (worker, worker_wrote) = passes
    assert (completer_wrote, worker_wrote) == (True, False)
    assert completer != worker
    assert world.gadgets.records["g-private"].owner == world.admin
    assert world.told_to(world.admin) == ["Max's account was disabled. Passed to you: 1 gadgets (g-private)."]
    record = (
        "SELECT passed::text || '/' || (holder IS NULL)::text || '/' || (administrator_told_at IS NOT NULL)::text "
        "FROM principal_ends WHERE principal = %s"
    )
    assert await column(record, world.maker) == (
        '[{"kind": "gadgets", "noun": "gadgets", "names": ["g-private"]}]/true/true'
    )


async def test_a_receiver_removed_between_the_pass_and_the_tell_leaves_the_tell_to_the_remover(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    held = Held(end_steps._tell)
    monkeypatch.setattr(end_steps, "_tell", held)

    async def end_the_maker() -> None:
        with acting_as(world.second_admin):
            await roles.set_principal_disabled(world.maker, True)

    async def remove_the_receiver() -> None:
        with acting_as(world.admin):
            await roles.delete_principal(world.second_admin)

    ended, removed = await _interleave(held, end_the_maker(), remove_the_receiver)

    assert not isinstance(ended, BaseException), ended
    assert not isinstance(removed, BaseException), removed
    assert world.told_to(world.second_admin) == []
    makers = [text for text in world.told_to(world.admin) if text.startswith("Max's")]
    assert makers == ["Max's account was disabled. Passed to you: 1 gadgets (g-private)."]
    told = "SELECT administrator FROM principal_ends WHERE principal = %s AND administrator_told_at IS NOT NULL"
    assert await column(told, world.maker) == world.admin


async def _the_maker_s_disable_lost_before_its_pass(world: ActsWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The maker disabled by the administrator, the end's worker lost before its pass and its hold lapsed."""
    held = Held(end_steps.lock_owned_records)
    monkeypatch.setattr(end_steps, "lock_owned_records", held)

    async def end_the_maker() -> None:
        with acting_as(world.admin):
            await roles.set_principal_disabled(world.maker, True)

    await lost_at(held, end_the_maker())
    await lapse_ends(world.maker)


async def test_a_transfer_of_a_record_an_open_end_claims_takes_it_out_of_the_end_s_tells(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    await _the_maker_s_disable_lost_before_its_pass(world, monkeypatch)

    await transfer_team_thing(world.admin, "gadgets", "g-private", None)
    await complete_once()
    with acting_as(world.second_admin):
        await roles.set_principal_disabled(world.maker, False)
    await complete_once()

    assert world.told_to(world.admin) == ["Max's account was disabled."]
    transferred, ended = world.told_to(world.maker)
    assert transferred.startswith("Ada transferred your gadget g-private to Ada at ")
    assert ended.startswith("Ada disabled your account at ")
    assert ended.endswith(". Nothing of yours passed to Ada.")
    assert await column("SELECT works_on::text FROM principal_ends WHERE principal = %s", world.maker) == (
        '{"pass": [], "expire": [], "remove": [], "revoke": []}'
    )


async def test_an_end_s_pass_waiting_on_a_transfer_s_lock_acts_on_the_claim_the_transfer_left(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    await _the_maker_s_disable_lost_before_its_pass(world, monkeypatch)
    held = Held(team_thing_transfer.insert_transfer_on)
    monkeypatch.setattr(team_thing_transfer, "insert_transfer_on", held)

    transferred, completed = await _interleave(
        held, transfer_team_thing(world.admin, "gadgets", "g-private", None), complete_once
    )

    assert not isinstance(transferred, BaseException), transferred
    assert not isinstance(completed, BaseException), completed
    assert world.gadgets.records["g-private"].owner == world.admin
    assert world.told_to(world.admin) == ["Max's account was disabled."]
    assert await column("SELECT passed::text FROM principal_ends WHERE principal = %s", world.maker) == "[]"
