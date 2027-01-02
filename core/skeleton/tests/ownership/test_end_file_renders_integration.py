"""A REAL Postgres exercise of the kept renders an account's end drops with the stored files it writes.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_contract.accounts import OwnedChoice
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tests._store_sql import fetch_store_value

from tai42_skeleton.access_control import principal_lifecycle
from tai42_skeleton.app import instance
from tai42_skeleton.app.bus.models import FleetResult
from tai42_skeleton.db.lock_keys import FIRST_PRINCIPAL_LOCK_KEY
from tai42_skeleton.ownership.completer import complete_once
from tai42_skeleton.ownership.owed_completion import PrincipalEndNotCompleteError
from tai42_skeleton.storage.kind_registration import stored_file_registration

from .._fakes.bus import FakeBus
from .._fakes.gated_stored_files import stage_content_store, stage_stored_file
from .._fakes.stored_file_ownership import (
    HeldMemoryRecords,
    MemoryStoredFileOwnership,
    install_stored_file_ownership,
)
from ._acts_world import ActsWorld, acting_as, acts_world, lapse_ends

pytestmark = pytest.mark.integration

__all__ = ["acts_world"]

_CLEARED = {"op": "clear_template_cache"}


class _GuardTakingBus(FakeBus):
    """A bus whose every publish waits until an administrator's act could take the principal guard's lock."""

    async def publish(self, *args: Any, **kwargs: Any) -> FleetResult:
        taken = fetch_store_value("SELECT pg_advisory_xact_lock(%s)", (FIRST_PRINCIPAL_LOCK_KEY,))
        await asyncio.wait_for(taken, WAIT_TIMEOUT_S)
        return await super().publish(*args, **kwargs)

    @property
    def told(self) -> list[dict[str, Any]]:
        """The ops published."""
        return [op for op, _targets, _local in self.publish_calls]


class _Records(MemoryStoredFileOwnership):
    """The files' records, whose lock of the file ``down`` names fails."""

    down: str | None = None

    @asynccontextmanager
    async def held(self, resource_ids: Collection[str]) -> AsyncIterator[HeldMemoryRecords]:
        if self.down in resource_ids:
            raise ConnectionError("the records' store is down")
        async with super().held(resource_ids) as held:
            yield held


def _stage(
    world: ActsWorld, monkeypatch: pytest.MonkeyPatch, *, own: int, shared: int
) -> tuple[_Records, _GuardTakingBus]:
    """``own`` files of the maker's and ``shared`` of the second administrator's shared with the maker by name."""
    stage_content_store(monkeypatch)
    records = _Records()
    install_stored_file_ownership(monkeypatch, records)
    instance.app.ownership.register(stored_file_registration())
    bus = _GuardTakingBus()
    monkeypatch.setattr(instance.app, "_bus", bus)
    for i in range(own):
        stage_stored_file(records, f"own-{i:02}.txt", "text", owner=world.maker)
    for i in range(shared):
        stage_stored_file(
            records,
            f"shared-{i:02}.txt",
            "text",
            owner=world.second_admin,
            visibility="shared",
            shared_with=[world.maker],
        )
    return records, bus


async def _remove(world: ActsWorld, owned: OwnedChoice) -> None:
    with acting_as(world.admin):
        await principal_lifecycle.delete_principal(world.maker, owned)


@pytest.mark.parametrize("choice", ["keep", "delete"])
async def test_an_end_tells_the_fleet_once_of_all_its_files_with_the_guard_free(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch, choice: OwnedChoice
) -> None:
    records, bus = _stage(acts_world, monkeypatch, own=20, shared=20)

    await _remove(acts_world, choice)

    owners = [record.owner for record in records.records.values()]
    assert owners.count(acts_world.admin) == (20 if choice == "keep" else 0)
    assert owners.count(acts_world.second_admin) == 20
    assert acts_world.maker not in owners
    assert all(record.visibility == "private" for record in records.records.values())
    assert bus.told == [_CLEARED]


async def test_an_end_that_fails_part_way_through_its_files_tells_the_fleet_of_those_it_wrote(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    records, bus = _stage(acts_world, monkeypatch, own=20, shared=0)
    records.down = "own-10.txt"

    with pytest.raises(PrincipalEndNotCompleteError, match="the records' store is down"):
        await _remove(acts_world, "keep")
    assert [record.owner for record in records.records.values()].count(acts_world.admin) == 10
    assert bus.told == [_CLEARED]

    records.down = None
    await lapse_ends(acts_world.maker)
    await complete_once()
    assert {record.owner for record in records.records.values()} == {acts_world.admin}
    assert bus.told == [_CLEARED, _CLEARED]


async def test_an_end_that_writes_no_file_tells_the_fleet_nothing(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _records, bus = _stage(acts_world, monkeypatch, own=0, shared=0)

    await _remove(acts_world, "keep")

    assert bus.told == []
