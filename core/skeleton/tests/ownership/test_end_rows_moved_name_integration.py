"""A REAL Postgres exercise of a record re-keyed while its owner's end is not done: the end follows its name.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest
from tai42_contract.accounts import OwnedChoice
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_contract.tools import ReferenceHolder
from tai42_kit.clients import client_ctx
from tests._store_sql import execute_store_sql

import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.access_control import principal_lifecycle
from tai42_skeleton.app import instance
from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations import OperationFailedError
from tai42_skeleton.operations.holders import JudgedConfig
from tai42_skeleton.operations.presets import rename as rename_door
from tai42_skeleton.operations.presets.displace import displace_record
from tai42_skeleton.operations.presets.ownership import preset_registration
from tai42_skeleton.operations.reference_graph import StoredPresets
from tai42_skeleton.ownership import principal_end
from tai42_skeleton.ownership.completer import complete_once
from tai42_skeleton.ownership.end_rows import (
    EndParty,
    EndRow,
    KindNames,
    RemovedNames,
    ThingHolders,
    WorksOn,
    close_end_on,
    insert_end_on,
    move_name_in_open_ends_on,
    open_ends_on,
    read_end_on,
)
from tai42_skeleton.ownership.owed_completion import PrincipalEndNotCompleteError
from tai42_skeleton.presets.quarantine import displaced_key

from .._fakes.preset_ownership import DEPLOYMENT_PRESET_FIELDS, store_preset_body
from .._fakes.team_kinds import GADGETS, KEEPSAKES
from ._acts_world import ActsWorld, acting_as, acts_world, gadget, lapse_ends, link

pytestmark = pytest.mark.integration

__all__ = ["acts_world"]

HOLDER = ReferenceHolder(kind="gadget", tag="gadgets", name="g-9", summary="gadget 'g-9' names it")


async def _removal_stopped_midway(world: ActsWorld, owned: OwnedChoice) -> None:
    """The maker removed under ``owned``, its end stopped before it removes or passes a thing."""
    world.links.records["c-1"] = link(world.maker)
    world.failing.add("c-1")
    with acting_as(world.admin), pytest.raises(PrincipalEndNotCompleteError, match="vendor down"):
        await principal_lifecycle.delete_principal(world.maker, owned)
    world.failing.clear()


async def _resumed(world: ActsWorld) -> None:
    await lapse_ends(world.maker)
    await complete_once()


async def _moved(principal: str, name: str, new_name: str) -> None:
    async with skeleton_transaction() as conn:
        await move_name_in_open_ends_on(conn, principal, GADGETS.key, name, new_name)


async def _read(end_id: str) -> EndRow:
    async with skeleton_transaction() as conn:
        return await read_end_on(conn, end_id)


async def _end_of(world: ActsWorld, principal: str, works_on: WorksOn, holders: list[ThingHolders]) -> EndRow:
    async with skeleton_transaction() as conn:
        return await insert_end_on(
            conn,
            end_id=str(uuid.uuid4()),
            principal=EndParty(principal=principal, name="Max", kind="human"),
            performer=EndParty(principal=world.admin, name="Ada", kind="human"),
            kind="removed",
            works_on=works_on,
            holders=holders,
            holder="worker",
        )


def _naming(name: str, other: str = "g-2") -> tuple[WorksOn, list[ThingHolders]]:
    """An end's claim and holders naming the gadget ``name`` everywhere an end names a record it removes or passes."""
    works_on = WorksOn(
        remove=[
            RemovedNames(GADGETS.key, "gadgets", [name, other], served_names={name: ["tool_a", "tool_b"]}),
            RemovedNames(KEEPSAKES.key, "keepsakes", ["g-1"]),
        ],
        passes=[KindNames(GADGETS.key, "gadgets", [other, name]), KindNames(KEEPSAKES.key, "keepsakes", ["g-1"])],
    )
    holders = [
        ThingHolders(GADGETS.key, "gadget", name, [HOLDER]),
        ThingHolders(KEEPSAKES.key, "keepsake", "g-1", [HOLDER]),
    ]
    return works_on, holders


async def test_a_name_is_moved_and_moved_back_everywhere_an_open_end_names_the_record(acts_world: ActsWorld) -> None:
    before = await _end_of(acts_world, acts_world.maker, *_naming("g-1"))
    works_on, holders = _naming("g-1~1")

    await _moved(acts_world.maker, "g-1", "g-1~1")
    assert await _read(before.id) == replace(before, works_on=works_on, holders=holders)

    await _moved(acts_world.maker, "g-1~1", "g-1")
    assert await _read(before.id) == before


async def test_every_open_end_of_the_owner_is_moved_and_no_other_end(acts_world: ActsWorld) -> None:
    world = acts_world
    done = await _end_of(world, world.maker, *_naming("g-1"))
    async with skeleton_transaction() as conn:
        await close_end_on(conn, done)
    another_s = await _end_of(world, world.second_admin, *_naming("g-1"))
    opened = [await _end_of(world, world.maker, *_naming("g-1")) for _ in range(2)]

    await _moved(world.maker, "g-1", "g-1~1")

    moved = _naming("g-1~1")
    for end in opened:
        row = await _read(end.id)
        assert (row.works_on, row.holders) == moved
    for end in (done, another_s):
        row = await _read(end.id)
        assert (row.works_on, row.holders) == (end.works_on, end.holders)


async def test_a_record_moved_midway_is_removed_under_its_new_name_with_what_depended_on_it(
    acts_world: ActsWorld,
) -> None:
    world = acts_world

    async def referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        return {name: [HOLDER] for name in names}

    instance.app.tools.register_delete_referee(referee, GADGETS.key)
    world.gadgets.records["g-1"] = gadget(world.maker)
    await _removal_stopped_midway(world, "delete")
    world.gadgets.records["g-1~1"] = world.gadgets.records.pop("g-1")
    world.gadgets.records["g-1"] = gadget(world.second_admin)
    await _moved(world.maker, "g-1", "g-1~1")

    await _resumed(world)

    assert {name: record.owner for name, record in world.gadgets.records.items()} == {"g-1": world.second_admin}
    assert [removed.names for removed in world.removals_told if removed.kind == GADGETS] == [("g-1~1",)]
    (told,) = world.told_to(world.admin)
    assert "1 gadgets (g-1~1)" in told
    assert "gadget g-1~1 (gadget 'g-9' names it)" in told


@pytest.fixture
async def stored_preset(acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """The name of a preset of the maker's in the real store, its kind one an end passes or removes."""

    async def no_setting_names_one(_op_name: str) -> JudgedConfig:
        return await JudgedConfig.build(await StoredPresets.read(), {}, {})

    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    monkeypatch.setattr(principal_end, "live_judged_config", no_setting_names_one)
    instance.app.ownership.register(preset_registration())
    name = f"relay_{uuid.uuid4().hex[:8]}"
    await store_preset_body(name, "echo", ownership={**DEPLOYMENT_PRESET_FIELDS, "owner": acts_world.maker})
    yield name
    await execute_store_sql(
        "DELETE FROM versioned_documents WHERE kind = 'preset' AND name = ANY(%s)", ([name, displaced_key(name, 1)],)
    )


async def test_a_preset_is_removed_with_its_owner_s_account_where_the_end_deletes(
    acts_world: ActsWorld, stored_preset: str
) -> None:
    world = acts_world
    kept = f"kept_{uuid.uuid4().hex[:8]}"
    await store_preset_body(kept, "echo", ownership={**DEPLOYMENT_PRESET_FIELDS, "owner": world.admin})
    try:
        with acting_as(world.admin):
            await principal_lifecycle.delete_principal(world.maker, "delete")

        with pytest.raises(PresetNotFoundError):
            await instance.app.presets.store.get_preset(stored_preset)
        assert (await instance.app.presets.store.preset_ownership(kept)).owner == world.admin
        (told,) = world.told_to(world.admin)
        assert f"1 presets ({stored_preset})" in told
    finally:
        await execute_store_sql("DELETE FROM versioned_documents WHERE kind = 'preset' AND name = %s", (kept,))


async def _claimed(principal: str) -> list[str]:
    async with skeleton_transaction() as conn:
        (row,) = await open_ends_on(conn, principal)
    return [name for group in row.works_on.passes for name in group.names]


async def test_a_preset_displaced_midway_passes_under_its_displaced_key(
    acts_world: ActsWorld, stored_preset: str
) -> None:
    name = stored_preset
    await _removal_stopped_midway(acts_world, "keep")

    await displace_record(name)
    assert await _claimed(acts_world.maker) == [displaced_key(name, 1)]
    await _resumed(acts_world)

    assert (await instance.app.presets.store.preset_ownership(displaced_key(name, 1))).owner == acts_world.admin
    (told,) = acts_world.told_to(acts_world.admin)
    assert f"Passed to you: 1 presets ({displaced_key(name, 1)})." in told


async def test_a_preset_displaced_midway_is_removed_under_its_displaced_key(
    acts_world: ActsWorld, stored_preset: str
) -> None:
    name = stored_preset
    await _removal_stopped_midway(acts_world, "delete")

    await displace_record(name)
    await _resumed(acts_world)

    with pytest.raises(PresetNotFoundError):
        await instance.app.presets.store.get_preset(displaced_key(name, 1))
    (told,) = acts_world.told_to(acts_world.admin)
    assert f"1 presets ({displaced_key(name, 1)})" in told


async def test_a_preset_moved_back_midway_passes_under_its_own_name(acts_world: ActsWorld, stored_preset: str) -> None:
    name = stored_preset
    await _removal_stopped_midway(acts_world, "keep")
    claimed: list[list[str]] = []

    async def refuse(_old: str, _new: str) -> None:
        claimed.append(await _claimed(acts_world.maker))
        raise RuntimeError("refused")

    instance.app.tools.register_rename_cascade(refuse)
    with pytest.raises(OperationFailedError, match="refused"):
        await displace_record(name)
    assert claimed == [[displaced_key(name, 1)]]
    assert await _claimed(acts_world.maker) == [name]
    await _resumed(acts_world)

    assert (await instance.app.presets.store.preset_ownership(name)).owner == acts_world.admin


async def test_a_preset_whose_owner_s_end_cannot_be_written_is_not_moved(
    acts_world: ActsWorld, stored_preset: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = stored_preset
    await _removal_stopped_midway(acts_world, "keep")

    async def moved_then_lost(*args: Any) -> None:
        await move_name_in_open_ends_on(*args)
        raise RuntimeError("the connection is lost")

    monkeypatch.setattr(rename_door, "move_name_in_open_ends_on", moved_then_lost)
    with pytest.raises(RuntimeError, match="the connection is lost"):
        await displace_record(name)

    assert await _claimed(acts_world.maker) == [name]
    assert (await instance.app.presets.store.preset_ownership(name)).owner == acts_world.maker
    with pytest.raises(PresetNotFoundError):
        await instance.app.presets.store.get_preset(displaced_key(name, 1))
