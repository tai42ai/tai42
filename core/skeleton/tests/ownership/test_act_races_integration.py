"""A REAL Postgres exercise of two acts on one record, or an act and an end, interleaved.

The first act is held at a point after it read what it acts on; the second is run until it has
finished or waits on a lock; then the first goes on. Each act decides on the record as the act
before it left it, and every principal a record is taken from is told.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.ownership import OwnedRecord, OwnershipAct
from tai42_kit.ownership import whole_store_registration
from tests._store_sql import execute_store_sql

from tai42_skeleton.access_control import principal_lifecycle
from tai42_skeleton.app import instance
from tai42_skeleton.ownership import end_steps, team_thing_transfer, team_things, transfer_settle
from tai42_skeleton.ownership.completer import complete_once
from tai42_skeleton.ownership.owed_completion import FormerOwnerNotToldError, PrincipalEndNotCompleteError
from tai42_skeleton.ownership.owner_write import owners_write
from tai42_skeleton.ownership.team_thing_refusals import TeamThingOutOfReachError
from tai42_skeleton.ownership.team_thing_transfer import transfer_team_thing

from .._fakes.ownership_check import set_ownership_gate
from .._fakes.team_kinds import WIDGETS, TeamKindStore, Widget
from ._acts_world import (
    ActsWorld,
    acting_as,
    acts_world,
    column,
    disable_the_maker,
    gadget,
    held_at_the_pass_s_lock,
    interleave,
    lapse_ends,
    link,
)
from ._held import Held, lost_at

pytestmark = pytest.mark.integration

__all__ = ["acts_world"]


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

    first, second = await interleave(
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
            await principal_lifecycle.set_principal_disabled(world.maker, True)

    transferred, ended = await interleave(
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
    with acting_as(world.second_admin), pytest.raises(PrincipalEndNotCompleteError, match="vendor down"):
        await principal_lifecycle.set_principal_disabled(world.maker, True)
    world.failing.clear()
    await lapse_ends(world.maker)
    held = _held_receiver(monkeypatch)

    transferred, completed = await interleave(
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
    with acting_as(world.second_admin), pytest.raises(PrincipalEndNotCompleteError, match="vendor down"):
        await principal_lifecycle.delete_principal(world.maker, "keep")
    world.failing.clear()
    await lapse_ends(world.maker)
    held = _held_receiver(monkeypatch)

    transferred, completed = await interleave(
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

    transferred, disabled = await interleave(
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

    async def remove_the_administrator() -> None:
        with acting_as(world.second_admin):
            await principal_lifecycle.delete_principal(world.admin, "keep")

    ended, removed = await interleave(held, disable_the_maker(world), remove_the_administrator)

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
    held = held_at_the_pass_s_lock(monkeypatch)
    passes: list[tuple[str, bool]] = []
    write_step_on = end_steps.write_step_on

    async def recorded(conn: Any, row: Any, holder: str, *, done: bool) -> bool:
        wrote = await write_step_on(conn, row, holder, done=done)
        if done:
            passes.append((holder, wrote))
        return wrote

    monkeypatch.setattr(end_steps, "write_step_on", recorded)

    async def complete_after_the_lapse() -> None:
        await lapse_ends(world.maker)
        await complete_once()

    ended, completed = await interleave(held, disable_the_maker(world), complete_after_the_lapse)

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
            await principal_lifecycle.set_principal_disabled(world.maker, True)

    async def remove_the_receiver() -> None:
        with acting_as(world.admin):
            await principal_lifecycle.delete_principal(world.second_admin, "keep")

    ended, removed = await interleave(held, end_the_maker(), remove_the_receiver)

    assert not isinstance(ended, BaseException), ended
    assert not isinstance(removed, BaseException), removed
    assert world.told_to(world.second_admin) == []
    makers = [text for text in world.told_to(world.admin) if text.startswith("Max's")]
    assert makers == ["Max's account was disabled. Passed to you: 1 gadgets (g-private)."]
    told = "SELECT administrator FROM principal_ends WHERE principal = %s AND administrator_told_at IS NOT NULL"
    assert await column(told, world.maker) == world.admin


async def _the_maker_s_disable_lost_before_its_pass(world: ActsWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The maker disabled by the administrator, the end's worker lost before its pass and its hold lapsed."""
    await lost_at(held_at_the_pass_s_lock(monkeypatch), disable_the_maker(world))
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
        await principal_lifecycle.set_principal_disabled(world.maker, False)
    await complete_once()

    assert world.told_to(world.admin) == ["Max's account was disabled."]
    transferred, ended = world.told_to(world.maker)
    assert transferred.startswith("Ada transferred your gadget g-private to Ada at ")
    assert ended.startswith("Ada disabled your account at ")
    assert ended.endswith(". Nothing of yours passed to Ada.")
    assert await column("SELECT works_on::text FROM principal_ends WHERE principal = %s", world.maker) == (
        '{"pass": [], "expire": [], "remove": [], "revoke": [], "release": [], "sandbox": []}'
    )


async def test_an_end_s_pass_waiting_on_a_transfer_s_lock_acts_on_the_claim_the_transfer_left(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    await _the_maker_s_disable_lost_before_its_pass(world, monkeypatch)
    held = Held(team_thing_transfer.insert_transfer)
    monkeypatch.setattr(team_thing_transfer, "insert_transfer", held)

    transferred, completed = await interleave(
        held, transfer_team_thing(world.admin, "gadgets", "g-private", None), complete_once
    )

    assert not isinstance(transferred, BaseException), transferred
    assert not isinstance(completed, BaseException), completed
    assert world.gadgets.records["g-private"].owner == world.admin
    assert world.told_to(world.admin) == ["Max's account was disabled."]
    assert await column("SELECT passed::text FROM principal_ends WHERE principal = %s", world.maker) == "[]"


async def _cut_before_its_landed_mark(world: ActsWorld, monkeypatch: pytest.MonkeyPatch, kind: str, name: str) -> None:
    """The administrator's transfer of a record to itself, its landed mark's write failed."""

    async def down(_conn: Any, _row_id: str) -> None:
        raise ConnectionError("database down")

    with monkeypatch.context() as cutting:
        cutting.setattr(transfer_settle, "mark_transfer_landed_on", down)
        with pytest.raises(FormerOwnerNotToldError):
            await transfer_team_thing(world.admin, kind, name, None)


async def _pass_over_two_kinds_against(
    world: ActsWorld, monkeypatch: pytest.MonkeyPatch, act: Callable[[TeamKindStore], Awaitable[Any]], *, cut: bool
) -> None:
    """Run ``act`` on the widget while the maker's pass, a cut transfer of its gadget settled, is held at the widgets'
    lock; both end, the end is done and the maker told of both transfers. ``cut``: the widget's is cut before."""
    widgets = TeamKindStore({"w-private": Widget(owner=world.maker)})
    instance.app.ownership.register(
        whole_store_registration(WIDGETS, read_all=widgets.read_all, rewrite=widgets.rewrite)
    )
    world.gadgets.records["g-private"] = gadget(world.maker)
    await _the_maker_s_disable_lost_before_its_pass(world, monkeypatch)
    await _cut_before_its_landed_mark(world, monkeypatch, "gadgets", "g-private")
    if cut:
        await _cut_before_its_landed_mark(world, monkeypatch, "widgets", "w-private")
    held = held_at_the_pass_s_lock(monkeypatch, WIDGETS)

    completed, acted = await interleave(held, complete_once(), lambda: act(widgets))

    assert not isinstance(completed, BaseException), completed
    assert not isinstance(acted, BaseException), acted
    assert await column("SELECT done_at IS NOT NULL FROM principal_ends WHERE principal = %s", world.maker)
    await execute_store_sql(
        "UPDATE owner_transfers SET lease_until = now() - interval '1 second' WHERE former_owner = %s", (world.maker,)
    )
    await complete_once()
    told = sorted(world.told_to(world.maker))
    assert [text.split(" to ")[0] for text in told] == [
        "Ada transferred your gadget g-private",
        "Ada transferred your widget w-private",
    ]
    assert world.told_to(world.admin) == ["Max's account was disabled."]


async def test_an_end_s_pass_over_two_kinds_and_an_owner_s_write_of_the_second_kind_s_record_both_end(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    set_ownership_gate(monkeypatch, enable=True)

    async def delete(widgets: TeamKindStore) -> None:
        async def read() -> OwnedRecord:
            return widgets.records["w-private"]

        with acting_as(world.admin):
            async with owners_write(WIDGETS, "w-private", OwnershipAct.DELETE, read=read):
                del widgets.records["w-private"]

    await _pass_over_two_kinds_against(world, monkeypatch, delete, cut=True)


async def test_an_end_s_pass_over_two_kinds_and_a_transfer_of_the_second_kind_s_record_both_end(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers

    async def transfer(_widgets: TeamKindStore) -> None:
        await transfer_team_thing(world.admin, "widgets", "w-private", None)

    await _pass_over_two_kinds_against(world, monkeypatch, transfer, cut=False)
