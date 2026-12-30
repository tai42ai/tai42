"""A REAL Postgres exercise of a removal's one choice: what it decides and removes, who is handed it, its reading.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import dataclasses
from typing import Any, cast

import pytest
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.accounts import OwnedChoice
from tai42_contract.accounts.errors import LastAdminError, PrincipalEndRefusedError
from tai42_contract.connectors import CONNECTION_KIND
from tai42_contract.tools import ReferenceHolder
from tests._store_sql import fetch_store_value

from tai42_skeleton.access_control import principal_lifecycle, role_surface
from tai42_skeleton.access_control.principals_mixin import LAST_ADMIN_MESSAGE
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app import instance
from tai42_skeleton.operations import principals as principals_door
from tai42_skeleton.operations._authority import Caller
from tai42_skeleton.ownership import end_steps
from tai42_skeleton.ownership.completer import complete_once
from tai42_skeleton.ownership.owed_completion import PrincipalEndNotCompleteError
from tai42_skeleton.ownership.principal_end import read_principal_end

from .._fakes.team_kinds import GADGETS, KEEPSAKES, Gadget
from ._acts_world import ActsWorld, Keepsake, acting_as, acts_world, column, gadget, lapse_ends, link
from ._held import Held, lost_at

pytestmark = pytest.mark.integration

__all__ = ["acts_world"]


async def _remove(world: ActsWorld, owned: OwnedChoice | None) -> None:
    with acting_as(world.admin):
        await principal_lifecycle.delete_principal(world.maker, owned)


async def _stands(principal: str) -> bool:
    return await column("SELECT count(*) FROM access_control_principals WHERE user_id = %s", principal) == 1


def _named_by(world: ActsWorld, holders: dict[str, list[str]]) -> list[frozenset[str]]:
    """Register a delete referee answering each gadget of ``holders`` as named by those gadgets; its asks recorded."""
    asked: list[frozenset[str]] = []

    async def referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        asked.append(names)
        return {
            name: [
                ReferenceHolder(
                    kind="gadget",
                    tag="gadgets",
                    name=holder,
                    summary=f"gadget {holder!r} names {name!r}",
                    owned_kind=GADGETS.key,
                )
                for holder in held_by
            ]
            for name, held_by in holders.items()
            if name in names
        }

    instance.app.tools.register_delete_referee(referee, GADGETS.key)
    return asked


async def test_an_end_reads_a_kind_s_store_as_often_for_twenty_records_as_for_one(acts_world: ActsWorld) -> None:
    reads: list[int] = []
    for principal, count in ((acts_world.maker, 1), (acts_world.second_admin, 20)):
        for i in range(count):
            shared = Gadget(owner=acts_world.admin, visibility="shared", shared_with=[principal])
            acts_world.gadgets.records[f"{principal}-shared-{i}"] = shared
            acts_world.gadgets.records[f"{principal}-kept-{i}"] = gadget(principal)
        before = acts_world.gadgets.reads
        with acting_as(acts_world.admin):
            await principal_lifecycle.delete_principal(principal, "keep")
        reads.append(acts_world.gadgets.reads - before)

    records = acts_world.gadgets.records
    assert len(records) == 42
    assert {(record.owner, record.visibility) for record in records.values()} == {(acts_world.admin, "private")}
    assert reads[1] == reads[0]


@pytest.mark.parametrize("owns", ["a team thing", "a shared connection"])
async def test_a_removal_with_no_choice_is_refused_where_the_account_owns_what_it_decides(
    acts_world: ActsWorld, owns: str
) -> None:
    world = acts_world
    if owns == "a team thing":
        world.gadgets.records["g-1"] = gadget(world.maker)
    else:
        world.links.records["c-1"] = link(world.maker, shared=True)

    with pytest.raises(PrincipalEndRefusedError, match=r"^Max owns things: choose to keep or delete them$"):
        await _remove(world, None)

    assert await _stands(world.maker)
    assert await column("SELECT count(*) FROM principal_ends WHERE principal = %s", world.maker) == 0


async def test_a_removal_with_no_choice_takes_an_account_owning_nothing_to_choose_about(acts_world: ActsWorld) -> None:
    world = acts_world
    world.links.records["c-1"] = link(world.maker)
    world.keepsakes["k-1"] = Keepsake(owner=world.maker)

    await _remove(world, None)

    assert not await _stands(world.maker)
    assert world.links.records == {}
    assert world.keepsakes == {}


async def _refused_together(performer: str, leaving: list[str], owned: OwnedChoice | None) -> str:
    with acting_as(performer), pytest.raises((LastAdminError, PrincipalEndRefusedError)) as refused:
        await principal_lifecycle.SkeletonAccountsAdminServices().refuse_removals(leaving, owned)
    return str(refused.value)


async def test_a_removal_of_several_with_no_choice_is_refused_where_any_owns_what_it_decides(
    acts_world: ActsWorld,
) -> None:
    world = acts_world
    world.gadgets.records["g-1"] = gadget(world.maker)

    for leaving in ([world.maker, world.service], [world.service, world.maker]):
        assert await _refused_together(world.admin, leaving, None) == ("Max owns things: choose to keep or delete them")


async def test_a_removal_of_several_is_refused_where_no_enabled_admin_is_left_once_all_are_gone(
    acts_world: ActsWorld,
) -> None:
    world = acts_world

    for leaving in ([world.admin, world.second_admin], [world.maker, world.second_admin, world.admin]):
        assert await _refused_together(world.service, leaving, None) == LAST_ADMIN_MESSAGE


async def test_a_removal_of_several_is_refused_where_the_one_who_would_receive_goes_too(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records["g-1"] = gadget(world.maker)

    for leaving in ([world.maker, world.admin], [world.admin, world.maker]):
        assert await _refused_together(world.admin, leaving, "keep") == (
            f"principal {world.maker} holds 1 things and they would pass to nobody: another administrator removes it"
        )


async def test_the_judgment_of_a_removal_of_several_that_nothing_refuses_writes_nothing(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records.update(
        {
            "g-1": gadget(world.maker),
            "g-2": Gadget(owner=world.admin, visibility="shared", shared_with=[world.service]),
        }
    )
    before = dict(world.gadgets.records)

    with acting_as(world.admin):
        await principal_lifecycle.refuse_removals([world.maker, world.service, "nobody"], "delete")

    assert world.gadgets.records == before
    assert await _stands(world.maker)
    assert await _stands(world.service)
    assert await column("SELECT count(*) FROM principal_ends WHERE principal = %s", world.maker) == 0


async def test_a_removal_that_deletes_removes_each_thing_and_hands_each_kind_what_was_removed(
    acts_world: ActsWorld,
) -> None:
    world = acts_world
    world.gadgets.records.update({"g-1": gadget(world.maker), "g-2": gadget(world.maker), "g-a": gadget(world.admin)})
    world.links.records.update({"c-1": link(world.maker), "c-shared": link(world.maker, shared=True)})
    world.keepsakes["k-1"] = Keepsake(owner=world.maker)

    await _remove(world, "delete")

    assert list(world.gadgets.records) == ["g-a"]
    assert world.links.records == {}
    assert world.keepsakes == {}
    assert sorted(world.revoked) == ["c-1", "c-shared"]
    assert [(removed.kind, removed.names, removed.served_names) for removed in world.removals_told] == [
        (CONNECTION_KIND, ("c-1", "c-shared"), ()),
        (KEEPSAKES, ("k-1",), ()),
        (GADGETS, ("g-1", "g-2"), ()),
    ]
    assert world.told_to(world.admin) == [
        "Max's account was removed. Revoked: 2 connections (c-1, c-shared). Removed with the account: 2 connections "
        "(c-1, c-shared), 1 keepsakes (k-1), 2 gadgets (g-1, g-2)."
    ]


async def test_a_removal_that_keeps_hands_on_only_what_went_with_the_account(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records["g-1"] = gadget(world.maker)
    world.links.records.update({"c-1": link(world.maker), "c-shared": link(world.maker, shared=True)})

    await _remove(world, "keep")

    assert world.gadgets.records["g-1"].owner == world.admin
    assert world.links.records["c-shared"].owner == world.admin
    assert world.revoked == ["c-1"]
    assert [(removed.kind, removed.names) for removed in world.removals_told] == [(CONNECTION_KIND, ("c-1",))]


async def test_what_was_removed_is_handed_on_where_its_first_hand_over_failed(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records["g-1"] = gadget(world.maker)
    world.failing.add("told")
    with pytest.raises(PrincipalEndNotCompleteError, match="the told kind is down"):
        await _remove(world, "delete")
    assert world.gadgets.records == {}
    assert await column("SELECT removed_with_account::text FROM principal_ends WHERE principal = %s", world.maker) == (
        "[]"
    )

    world.failing.clear()
    await lapse_ends(world.maker)
    await complete_once()

    assert [(removed.kind, removed.names) for removed in world.removals_told] == [(GADGETS, ("g-1",))]
    assert world.told_to(world.admin) == ["Max's account was removed. Removed with the account: 1 gadgets (g-1)."]


async def test_a_removal_lost_after_one_kind_s_removal_does_not_hand_that_kind_on_again(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-1"] = gadget(world.maker)
    world.keepsakes["k-1"] = Keepsake(owner=world.maker)
    held = Held(end_steps.lock_owned_records, when=lambda _conn, kind, _names: kind == GADGETS.key)
    monkeypatch.setattr(end_steps, "lock_owned_records", held)
    await lost_at(held, _remove(world, "delete"))

    await lapse_ends(world.maker)
    await complete_once()

    assert [removed.names for removed in world.removals_told] == [("k-1",), ("g-1",)]


async def test_a_listed_connection_that_is_another_s_by_its_step_is_left_as_it_is(acts_world: ActsWorld) -> None:
    world = acts_world
    world.links.records.update({"c-1": link(world.maker), "c-down": link(world.maker)})
    world.failing.add("c-1")
    with pytest.raises(PrincipalEndNotCompleteError, match="vendor down"):
        await _remove(world, None)
    world.failing.clear()
    world.links.records["c-1"] = link(world.second_admin)

    await lapse_ends(world.maker)
    await complete_once()

    assert list(world.links.records) == ["c-1"]
    assert (world.links.records["c-1"].owner, world.links.records["c-1"].state) == (world.second_admin, "ok")
    assert world.revoked == ["c-down"]
    assert world.told_to(world.admin) == [
        "Max's account was removed. Revoked: 1 connections (c-down). Removed with the account: 1 connections (c-down)."
    ]


async def test_what_others_use_of_a_removed_thing_is_written_on_the_record_and_told(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records.update(
        {name: gadget(world.maker) for name in ("g-1", "g-2", "g-3")}
        | {"g-user": gadget(world.second_admin, shared=True)}
    )
    asked = _named_by(world, {"g-1": ["g-user", "g-2"], "g-2": ["g-3"]})

    await _remove(world, "delete")

    assert asked == [frozenset({"g-1", "g-2", "g-3"})]
    recorded = cast(
        "list[dict[str, Any]]",
        await fetch_store_value("SELECT holders FROM principal_ends WHERE principal = %s", (world.maker,)),
    )
    assert [(thing["kind"], thing["noun"], thing["name"]) for thing in recorded] == [("gadgets", "gadget", "g-1")]
    assert [holder["name"] for holder in recorded[0]["holders"]] == ["g-user"]
    (told,) = world.told_to(world.admin)
    assert told.endswith("Used by others, whose uses fail from now on: gadget g-1 (gadget 'g-user' names 'g-1').")


async def test_the_reading_names_what_the_choice_decides_and_what_others_use_and_writes_nothing(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records.update({"g-1": gadget(world.maker), "g-user": gadget(world.second_admin, shared=True)})
    world.links.records.update({"c-1": link(world.maker), "c-shared": link(world.maker, shared=True)})
    world.keepsakes["k-1"] = Keepsake(owner=world.maker)
    asked = _named_by(world, {"g-1": ["g-user"]})

    async def administrator() -> Caller:
        return Caller(caller_id=world.admin, policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim=None)

    monkeypatch.setattr(principals_door, "resolve_caller", administrator)
    with acting_as(world.admin):
        view = await principals_door.read_principal_end(world.maker)

    assert view.model_dump()["owns"] == [
        {"kind": "connections", "noun": "connections", "names": ["c-shared"]},
        {"kind": "gadgets", "noun": "gadgets", "names": ["g-1"]},
    ]
    (thing,) = view.used_by_others
    assert thing.model_dump(exclude={"holders"}) == {"kind": "gadgets", "noun": "gadget", "name": "g-1"}
    assert [holder.name for holder in thing.holders] == ["g-user"]
    assert asked == [frozenset({"g-1"})]
    assert await _stands(world.maker)
    assert "g-1" in world.gadgets.records
    assert await column("SELECT count(*) FROM principal_ends WHERE principal = %s", world.maker) == 0


async def test_a_removal_that_deletes_a_kind_nothing_removes_raises_with_nothing_written_and_is_read(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-1"] = gadget(world.maker)
    facet = type(instance.app.ownership)
    registration = facet.registration

    def without_a_removal(ownership: Any, kind: str) -> Any:
        return dataclasses.replace(registration(ownership, kind), remove_with_owner=None)

    monkeypatch.setattr(facet, "registration", without_a_removal)
    with pytest.raises(ValueError, match=r"^owned kind gadgets removes no record with its owner's account$"):
        await _remove(world, "delete")

    assert await _stands(world.maker)
    assert world.gadgets.records["g-1"].owner == world.maker
    with acting_as(world.admin):
        reading = await read_principal_end(world.maker)
    assert [group.names for group in reading.owns] == [["g-1"]]


@pytest.mark.parametrize("access_control", [True, False])
async def test_a_passed_record_that_names_no_key_is_told_where_its_kind_fires_as_one(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch, access_control: bool
) -> None:
    world = acts_world
    world.gadgets.records.update({"g-1": gadget(world.maker, runs_as=world.maker), "g-a": gadget(world.admin)})
    monkeypatch.setattr(end_steps, "_KEYED_KINDS", frozenset({GADGETS.key}))
    monkeypatch.setattr(end_steps, "access_control_settings", lambda: AccessControlSettings(enable=access_control))

    await _remove(world, "keep")

    assert world.gadgets.records["g-1"].runs_as is None
    (told,) = world.told_to(world.admin)
    assert ("Need a key of yours to run as: g-1 " in told) is access_control


async def test_an_id_is_not_created_again_while_its_removed_principal_s_end_is_not_complete(
    acts_world: ActsWorld,
) -> None:
    world = acts_world
    await role_surface.seed_default_roles()
    world.links.records["c-1"] = link(world.maker)
    world.failing.add("c-1")
    with pytest.raises(PrincipalEndNotCompleteError, match="vendor down"):
        await _remove(world, None)

    async def create() -> None:
        await principal_lifecycle.create_principal(
            world.maker, kind="human", display_name="Max", created_by=world.admin, role="viewer"
        )

    with pytest.raises(ValueError, match=r"was removed and its end is not yet complete$"):
        await create()
    assert not await _stands(world.maker)

    world.failing.clear()
    await lapse_ends(world.maker)
    await complete_once()
    await create()
    assert await _stands(world.maker)
