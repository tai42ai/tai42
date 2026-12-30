"""A REAL Postgres exercise of what a removed principal leaves under its id: shares naming it, and its sessions.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

from typing import Any, Literal

import pytest
from tai42_contract.accounts.errors import PrincipalEndRefusedError
from tai42_contract.ownership import OwnedRecord
from tests._store_sql import execute_store_sql

from tai42_skeleton.access_control import principal_lifecycle, role_surface
from tai42_skeleton.ownership.completer import complete_once
from tai42_skeleton.ownership.owed_completion import PrincipalEndNotCompleteError

from .._fakes.team_kinds import Gadget
from ._acts_world import (
    ActsWorld,
    acting_as,
    acts_world,
    add_session,
    column,
    disable_the_maker,
    gadget,
    lapse_ends,
)

pytestmark = pytest.mark.integration

__all__ = ["acts_world"]


def _shared(owner: str, share_with: list[str] | Literal["*"]) -> Gadget:
    return Gadget(owner=owner, visibility="shared", shared_with=share_with)


async def _remove(world: ActsWorld) -> None:
    with acting_as(world.admin):
        await principal_lifecycle.delete_principal(world.maker, "keep")


async def _create_again(world: ActsWorld) -> None:
    await role_surface.seed_default_roles()
    await principal_lifecycle.create_principal(
        world.maker, kind="human", display_name="Max", created_by=world.admin, role="viewer"
    )


async def _released(world: ActsWorld) -> Any:
    return await column("SELECT released FROM principal_ends WHERE principal = %s", world.maker)


def _sharing(record: OwnedRecord) -> tuple[str, Any]:
    return record.visibility, record.shared_with


async def test_a_later_account_under_the_id_reaches_nothing_shared_with_the_removed_one(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records.update(
        {
            "g-sole": _shared(world.admin, [world.maker]),
            "g-several": _shared(world.second_admin, [world.service, world.maker]),
            "g-others": _shared(world.admin, [world.service]),
            "g-everyone": _shared(world.admin, "*"),
        }
    )

    await _remove(world)
    await _create_again(world)

    records = world.gadgets.records
    assert not records["g-sole"].is_shared_with(world.maker)
    assert not records["g-several"].is_shared_with(world.maker)
    assert {name: _sharing(record) for name, record in records.items()} == {
        "g-sole": ("private", None),
        "g-several": ("shared", [world.service]),
        "g-others": ("shared", [world.service]),
        "g-everyone": ("shared", "*"),
    }
    assert [record.owner for record in records.values()] == [
        world.admin,
        world.second_admin,
        world.admin,
        world.admin,
    ]
    assert await _released(world) == [{"kind": "gadgets", "noun": "gadgets", "names": ["g-sole", "g-several"]}]
    assert world.told_to(world.admin) == ["Max's account was removed."]


async def test_an_administrator_who_owns_nothing_removes_itself_and_is_released_from_what_was_shared_with_it(
    acts_world: ActsWorld,
) -> None:
    world = acts_world
    world.gadgets.records["g-sole"] = _shared(world.admin, [world.second_admin])

    with acting_as(world.second_admin):
        await principal_lifecycle.delete_principal(world.second_admin, None)

    assert await column("SELECT count(*) FROM access_control_principals WHERE user_id = %s", world.second_admin) == 0
    assert _sharing(world.gadgets.records["g-sole"]) == ("private", None)
    assert world.told_to(world.admin) == ["Bea's account was removed."]
    assert world.told_to(world.second_admin) == []


async def test_a_self_removal_s_release_that_failed_is_completed_from_the_record(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-sole"] = _shared(world.admin, [world.second_admin])
    rewrite = world.gadgets.rewrite

    async def store_down(_name: str, _as_read: OwnedRecord, _new: OwnedRecord) -> None:
        raise RuntimeError("the store is down")

    monkeypatch.setattr(world.gadgets, "rewrite", store_down)
    with acting_as(world.second_admin), pytest.raises(PrincipalEndNotCompleteError, match="the store is down"):
        await principal_lifecycle.delete_principal(world.second_admin, None)
    assert world.gadgets.records["g-sole"].is_shared_with(world.second_admin)

    monkeypatch.setattr(world.gadgets, "rewrite", rewrite)
    await lapse_ends(world.second_admin)
    await complete_once()

    assert _sharing(world.gadgets.records["g-sole"]) == ("private", None)
    assert world.told_to(world.admin) == ["Bea's account was removed."]
    assert await column(
        "SELECT done_at IS NOT NULL AND administrator_told_at IS NOT NULL AND holder IS NULL "
        "FROM principal_ends WHERE principal = %s",
        world.second_admin,
    )


async def test_a_self_removal_is_refused_with_the_count_of_what_it_holds_and_not_of_the_shares_naming_it(
    acts_world: ActsWorld,
) -> None:
    world = acts_world
    world.gadgets.records.update(
        {"g-own": gadget(world.second_admin), "g-sole": _shared(world.admin, [world.second_admin])}
    )

    with acting_as(world.second_admin), pytest.raises(PrincipalEndRefusedError) as refused:
        await principal_lifecycle.delete_principal(world.second_admin, "delete")

    assert str(refused.value) == (
        f"principal {world.second_admin} holds 1 things and they would pass to nobody: another administrator removes it"
    )
    assert world.gadgets.records["g-sole"].is_shared_with(world.second_admin)


async def test_a_removal_with_shares_to_release_and_no_administrator_bound_is_refused(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records["g-sole"] = _shared(world.admin, [world.maker])

    with acting_as(None), pytest.raises(PrincipalEndRefusedError) as refused:
        await principal_lifecycle.delete_principal(world.maker, None)

    assert str(refused.value) == (
        f"the end of principal {world.maker} has 1 things to settle and no administrator is bound to perform it"
    )
    assert world.gadgets.records["g-sole"].is_shared_with(world.maker)
    assert await column("SELECT count(*) FROM access_control_principals WHERE user_id = %s", world.maker) == 1


async def test_a_disable_releases_no_share(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records.update({"g-own": gadget(world.maker), "g-sole": _shared(world.admin, [world.maker])})

    await disable_the_maker(world)

    assert world.gadgets.records["g-sole"].is_shared_with(world.maker)
    assert await _released(world) == []


async def test_a_release_that_failed_midway_is_completed_from_the_record(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    names = ["g-1", "g-2", "g-3"]
    world.gadgets.records.update({name: _shared(world.admin, [world.maker]) for name in names})
    rewrite = world.gadgets.rewrite
    rewritten: list[str] = []

    async def failing_at_the_second(name: str, as_read: OwnedRecord, new: OwnedRecord) -> None:
        if name == "g-2" and "g-2" not in rewritten:
            rewritten.append(name)
            raise RuntimeError("the store is down")
        rewritten.append(name)
        await rewrite(name, as_read, new)

    monkeypatch.setattr(world.gadgets, "rewrite", failing_at_the_second)
    with pytest.raises(PrincipalEndNotCompleteError, match="the store is down"):
        await _remove(world)
    assert world.gadgets.records["g-3"].is_shared_with(world.maker)
    with pytest.raises(ValueError, match=r"was removed and its end is not yet complete$"):
        await _create_again(world)
    del world.gadgets.records["g-3"]

    await lapse_ends(world.maker)
    await complete_once()

    assert {name: _sharing(record) for name, record in world.gadgets.records.items()} == {
        "g-1": ("private", None),
        "g-2": ("private", None),
    }
    assert rewritten == ["g-1", "g-2", "g-2"]
    assert await _released(world) == [{"kind": "gadgets", "noun": "gadgets", "names": ["g-1", "g-2", "g-3"]}]


async def test_a_removal_removes_the_account_s_sessions_and_the_id_waits_for_them(acts_world: ActsWorld) -> None:
    world = acts_world
    live = await add_session(world.maker)
    ended = await add_session(world.maker, ended=True)
    others = await add_session(world.admin)

    await _remove(world)

    commands = "SELECT array_agg(kind ORDER BY id) FROM session_commands WHERE session_id = %s"
    due = "SELECT removal_at <= now() FROM sessions WHERE id = %s"
    assert await column(commands, live) == ["expire", "remove"]
    assert await column(commands, ended) == ["remove"]
    assert await column(commands, others) is None
    assert await column(due, live) is True
    assert await column(due, ended) is True
    assert await column(due, others) is None
    assert world.served[0] == live
    assert sorted(world.served[1:]) == sorted([live, ended])
    (removed,) = await column("SELECT removed_with_account FROM principal_ends WHERE principal = %s", world.maker)
    assert (removed["kind"], sorted(removed["names"])) == ("sessions", sorted([live, ended]))

    with pytest.raises(ValueError, match=r"was removed and its end is not yet complete$"):
        await _create_again(world)
    await execute_store_sql("DELETE FROM sessions WHERE owner = %s", (world.maker,))
    await _create_again(world)
    assert await column("SELECT count(*) FROM access_control_principals WHERE user_id = %s", world.maker) == 1


async def test_a_disable_keeps_the_account_s_sessions_to_their_retention(acts_world: ActsWorld) -> None:
    world = acts_world
    live = await add_session(world.maker)
    ended = await add_session(world.maker, ended=True)

    await disable_the_maker(world)

    assert await column("SELECT count(*) FROM sessions WHERE owner = %s AND removal_at IS NULL", world.maker) == 2
    assert await column("SELECT array_agg(kind) FROM session_commands WHERE session_id = %s", live) == ["expire"]
    assert await column("SELECT count(*) FROM session_commands WHERE session_id = %s", ended) == 0


async def test_a_thing_the_end_works_on_twice_is_held_once(acts_world: ActsWorld) -> None:
    world = acts_world
    await add_session(world.second_admin)
    try:
        with acting_as(world.second_admin), pytest.raises(PrincipalEndRefusedError) as refused:
            await principal_lifecycle.delete_principal(world.second_admin, None)
    finally:
        await execute_store_sql("DELETE FROM sessions WHERE owner = %s", (world.second_admin,))
    assert str(refused.value) == (
        f"principal {world.second_admin} holds 1 things and they would pass to nobody: another administrator removes it"
    )
