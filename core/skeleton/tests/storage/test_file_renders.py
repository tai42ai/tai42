"""The kept renders of the stored files: dropped here at each write, in the fleet once a write or once an act."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_kit.time_testing import park_until

from tai42_skeleton.app import instance
from tai42_skeleton.storage.file_renders import remove_files, renders_dropped_once, write_file_readers

from .._fakes.bus import FakeBus
from .._fakes.gated_stored_files import stage_content_store

_CLEARED = {"op": "clear_template_cache"}


@pytest.fixture
def bus(monkeypatch: pytest.MonkeyPatch) -> FakeBus:
    stage_content_store(monkeypatch)
    bus = FakeBus()
    monkeypatch.setattr(instance.app, "_bus", bus)
    return bus


def _told(bus: FakeBus) -> list[dict[str, Any]]:
    return [op for op, _targets, _local in bus.publish_calls]


async def _written() -> None:
    return None


async def _refused() -> None:
    raise ConnectionError("the store is down")


async def test_an_act_drops_this_process_s_renders_at_each_write_and_the_fleet_s_at_its_end(bus: FakeBus) -> None:
    manager = instance.app.storage.resource_manager
    async with renders_dropped_once():
        for resource_id in ("a.txt", "b.txt"):
            before = manager.generation
            await write_file_readers(resource_id, _written)
            assert manager.generation > before
        await remove_files(_written)
        assert _told(bus) == []
    assert _told(bus) == [_CLEARED]

    await write_file_readers("a.txt", _written)
    assert _told(bus) == [_CLEARED, {"op": "evict_template", "path": "a.txt"}]


async def test_an_act_whose_only_write_was_refused_tells_the_fleet_nothing(bus: FakeBus) -> None:
    with pytest.raises(ConnectionError):
        async with renders_dropped_once():
            await write_file_readers("a.txt", _refused)
    assert _told(bus) == []


async def test_an_act_whose_removal_failed_tells_the_fleet_and_raises_the_removal_s_error(bus: FakeBus) -> None:
    with pytest.raises(ConnectionError, match=r"^the store is down$"):
        async with renders_dropped_once():
            await remove_files(_refused)
    assert _told(bus) == [_CLEARED]


async def test_a_task_that_outlives_the_act_it_was_started_in_tells_the_fleet_itself(bus: FakeBus) -> None:
    act_ended = asyncio.Event()

    async def writes_later() -> None:
        await park_until(act_ended)
        await write_file_readers("late.txt", _written)

    async with renders_dropped_once():
        started = asyncio.create_task(writes_later())
    act_ended.set()
    await started
    assert _told(bus) == [{"op": "evict_template", "path": "late.txt"}]
