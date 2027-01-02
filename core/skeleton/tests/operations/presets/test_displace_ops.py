"""A preset whose name another took: moved to its displaced key by a module's seed, then renamed or deleted there."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_contract.presets import PresetSeed
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.app import instance
from tai42_skeleton.operations.errors import ConflictError, OperationFailedError
from tai42_skeleton.operations.presets import rename as rename_door
from tai42_skeleton.operations.presets.create import PresetSeedRefusedError, apply_preset_seeds
from tai42_skeleton.operations.presets.delete import delete_preset
from tai42_skeleton.operations.presets.read import preset_referees
from tai42_skeleton.operations.presets.rename import rename_preset
from tai42_skeleton.ownership import owner_write as owner_write_module

from ..._fakes.live_principals import every_owner_live
from ..._fakes.ownership_check import set_ownership_gate
from ..._fakes.preset_ownership import DEPLOYMENT_PRESET_FIELDS, store_preset_body
from .conftest import _create, _manifest

pytestmark = pytest.mark.usefixtures("door_context", "as_the_platform")


@pytest.fixture(autouse=True)
def _no_referee_or_cascade_left() -> Any:
    yield
    instance.app._rename_referee_registry.reset()
    instance.app._rename_cascade_registry.reset()


def _register_seed(name: str = "relay") -> None:
    instance.app.presets.register_seed(PresetSeed(name=name, description="seeded", base_tool="echo"))


async def _rebuild() -> None:
    """The preset steps of a build: the rehydrate, then the seeds."""
    await instance.app.preset_manager.rehydrate()
    await apply_preset_seeds()


async def _stored(name: str) -> tuple[int, str]:
    active = await instance.app.presets.store.get_preset(name)
    return active.id, (await instance.app.presets.store.get_active_body(name)).base_tool


async def _displaced_in_place(name: str = "weather") -> None:
    """A stored preset standing under the name of a tool of the manifest."""
    await store_preset_body(name, "echo", {"text": "mine"})
    await instance.app.preset_manager.rehydrate()
    assert instance.app.preset_manager.displaced_from(name) == name


def _record_cascades() -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    async def cascade(old: str, new: str) -> None:
        calls.append((old, new))

    instance.app._rename_cascade_registry.reset()
    instance.app.tools.register_rename_cascade(cascade)
    return calls


def _record_moves_in_ends(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Every principal live under access control, no end of theirs on record: each move asked of their ends recorded."""
    set_ownership_gate(monkeypatch, enable=True)
    every_owner_live(monkeypatch)
    moves: list[tuple[str, ...]] = []

    async def move(_conn: Any, *moved: str) -> None:
        moves.append(moved)

    monkeypatch.setattr(rename_door, "move_name_in_open_ends_on", move)
    return moves


async def _refuse_every_holder(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    raise AssertionError(f"holders asked for {sorted(names)}")


# -- a seed takes its name -----------------------------------------------------


def test_a_seed_moves_another_preset_off_its_name_to_its_displaced_key(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            meta = instance.app.tool_meta.store
            await _create("relay", fixed_kwargs={"units": "v"})
            await meta.merge_meta("relay", patch={"display_name": "Mine"})
            moved_id, _ = await _stored("relay")
            calls = _record_cascades()
            _register_seed()

            await _rebuild()

            assert await _stored("relay~1") == (moved_id, "weather")
            assert (await instance.app.presets.store.preset_ownership("relay~1")).seeded_as is None
            assert (await _stored("relay"))[1] == "echo"
            assert (await instance.app.presets.store.preset_ownership("relay")).seeded_as == "relay"
            assert instance.app.preset_manager.is_registered("relay")
            assert not instance.app.preset_manager.is_quarantined("relay")
            assert instance.app.preset_manager.displaced_from("relay~1") == "relay"
            assert calls == [("relay", "relay~1")]
            moved = await meta.get_meta("relay~1")
            assert moved is not None
            assert moved.display_name == "Mine"
            assert await meta.get_meta("relay") is None

    asyncio.run(run())


def test_a_displaced_preset_takes_the_least_key_no_record_holds(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            for name in ("relay", "relay~1", "relay~3"):
                await store_preset_body(name, "weather")
            moved_id, _ = await _stored("relay")
            _register_seed()

            await _rebuild()

            assert (await _stored("relay~2"))[0] == moved_id

    asyncio.run(run())


def test_the_record_a_seed_wrote_stays_at_every_later_build(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            _register_seed()
            await _rebuild()
            written = await _stored("relay")
            calls = _record_cascades()

            await _rebuild()

            assert await _stored("relay") == written
            assert [record.name for record in await instance.app.presets.store.list_presets()] == ["relay"]
            assert calls == []

    asyncio.run(run())


def test_a_seed_whose_name_a_tool_holds_moves_no_record(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await store_preset_body("weather", "echo")
            stored = await _stored("weather")
            _register_seed("weather")

            with pytest.raises(PresetSeedRefusedError, match="weather is taken by the manifest entry fx"):
                await _rebuild()

            assert await _stored("weather") == stored

    asyncio.run(run())


def test_a_refusing_cascade_moves_the_record_back_and_stops_the_seed(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            meta = instance.app.tool_meta.store
            await store_preset_body("relay", "weather")
            await meta.merge_meta("relay", patch={"display_name": "Mine"})
            stored = await _stored("relay")
            calls = _record_cascades()

            async def refuse(old: str, new: str) -> None:
                raise RuntimeError("the wiring store is down")

            instance.app.tools.register_rename_cascade(refuse)
            _register_seed()

            with pytest.raises(PresetSeedRefusedError, match="the wiring store is down"):
                await _rebuild()

            assert await _stored("relay") == stored
            assert calls == [("relay", "relay~1"), ("relay~1", "relay")]
            kept = await meta.get_meta("relay")
            assert kept is not None
            assert kept.display_name == "Mine"
            with pytest.raises(PresetNotFoundError):
                await instance.app.presets.store.get_preset("relay~1")

    asyncio.run(run())


def test_the_move_and_the_move_back_reach_the_owner_s_ends_under_the_write_lock(versioning_pg, monkeypatch) -> None:
    locked: list[tuple[str, tuple[str, ...]]] = []
    moves = _record_moves_in_ends(monkeypatch)
    real_locked = owner_write_module.records_locked_under_share

    @asynccontextmanager
    async def recording(kind: str, names: Collection[str]) -> AsyncIterator[Any]:
        async with real_locked(kind, names) as share:
            locked.append((kind, tuple(names)))
            yield share

    monkeypatch.setattr(owner_write_module, "records_locked_under_share", recording)

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await store_preset_body("relay", "weather", ownership={**DEPLOYMENT_PRESET_FIELDS, "owner": "alice"})

            async def refuse(old: str, new: str) -> None:
                raise RuntimeError("refused")

            instance.app._rename_cascade_registry.reset()
            instance.app.tools.register_rename_cascade(refuse)
            _register_seed()
            with pytest.raises(PresetSeedRefusedError, match="refused"):
                await _rebuild()

    asyncio.run(run())
    assert locked == [("presets", ("relay",)), ("presets", ("relay~1",))]
    assert moves == [("alice", "presets", "relay", "relay~1"), ("alice", "presets", "relay~1", "relay")]


def test_a_move_past_a_taken_key_is_made_in_the_owner_s_ends_once(versioning_pg, monkeypatch) -> None:
    moves = _record_moves_in_ends(monkeypatch)

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await store_preset_body("relay~1", "weather")
            await store_preset_body("relay", "weather", ownership={**DEPLOYMENT_PRESET_FIELDS, "owner": "alice"})
            _register_seed()
            await _rebuild()

    asyncio.run(run())
    assert moves == [("alice", "presets", "relay", "relay~2")]


def test_a_record_its_owner_s_ends_cannot_follow_is_not_moved(versioning_pg, monkeypatch) -> None:
    _record_moves_in_ends(monkeypatch)

    async def lost(*_args: Any) -> None:
        raise RuntimeError("the store is down")

    monkeypatch.setattr(rename_door, "move_name_in_open_ends_on", lost)

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await store_preset_body("relay", "weather", ownership={**DEPLOYMENT_PRESET_FIELDS, "owner": "alice"})
            stored = await _stored("relay")
            _register_seed()

            with pytest.raises(RuntimeError, match="the store is down"):
                await _rebuild()

            assert await _stored("relay") == stored
            with pytest.raises(PresetNotFoundError):
                await instance.app.presets.store.get_preset("relay~1")

    asyncio.run(run())


# -- the rename that frees a displaced preset ----------------------------------


def test_a_preset_under_its_displaced_key_is_renamed_with_no_holder_asked(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            meta = instance.app.tool_meta.store
            await store_preset_body("relay", "weather")
            await meta.merge_meta("relay", patch={"display_name": "Mine"})
            _register_seed()
            await _rebuild()
            instance.app.tools.register_rename_referee(_refuse_every_holder)
            calls = _record_cascades()

            preview = await preset_referees(name="relay~1", action="rename")
            await rename_preset(name="relay~1", new_name="status")

            assert preview == {"action": "rename", "holders": []}
            assert calls == [("relay~1", "status")]
            assert instance.app.preset_manager.is_registered("status")
            assert instance.app.preset_manager.is_registered("relay")
            moved = await meta.get_meta("status")
            assert moved is not None
            assert moved.display_name == "Mine"
            assert await meta.get_meta("relay~1") is None

    asyncio.run(run())


def test_a_preset_displaced_in_place_leaves_the_tool_of_its_name_untouched(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            meta = instance.app.tool_meta.store
            await _displaced_in_place()
            await meta.merge_meta("weather", patch={"display_name": "The tool's"})
            await meta.merge_meta("status", patch={"display_name": "Left behind"})
            instance.app._rename_referee_registry.reset()
            instance.app.tools.register_rename_referee(_refuse_every_holder)
            calls = _record_cascades()

            assert await preset_referees(name="weather", action="rename") == {
                "action": "rename",
                "holders": [],
            }
            await rename_preset(name="weather", new_name="status")

            tools = await instance.app.tools.get_tools()
            assert {"weather", "status"} <= set(tools)
            assert instance.app.preset_manager.is_registered("status")
            assert not instance.app.preset_manager.is_quarantined("weather")
            assert calls == []
            kept = await meta.get_meta("weather")
            assert kept is not None
            assert kept.display_name == "The tool's"
            assert await meta.get_meta("status") is None

    asyncio.run(run())


def test_a_displaced_preset_whose_new_name_cannot_bind_stands_where_it_stood(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _displaced_in_place()
            stored = await _stored("weather")

            async def cannot_bind(name: str) -> None:
                raise RuntimeError("the bind failed")

            monkeypatch.setattr(instance.app.preset_manager, "reload", cannot_bind)
            with pytest.raises(RuntimeError, match="the bind failed"):
                await rename_preset(name="weather", new_name="status")

            assert await _stored("weather") == stored
            assert instance.app.preset_manager.displaced_from("weather") == "weather"

    asyncio.run(run())


def test_a_refusing_cascade_moves_a_displaced_preset_back_to_its_key(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await store_preset_body("relay", "weather")
            _register_seed()
            await _rebuild()
            stored = await _stored("relay~1")

            async def refuse(old: str, new: str) -> None:
                raise RuntimeError("refused")

            instance.app._rename_cascade_registry.reset()
            instance.app.tools.register_rename_cascade(refuse)
            with pytest.raises(OperationFailedError, match="refused"):
                await rename_preset(name="relay~1", new_name="status")

            assert await _stored("relay~1") == stored
            assert "status" not in await instance.app.tools.get_tools()

    asyncio.run(run())


def test_a_preset_conflicted_for_another_cause_is_not_renamed(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await store_preset_body("relay", "no_such_tool")
            await instance.app.preset_manager.rehydrate()
            refusal = r"^preset 'relay' is conflicted: "

            with pytest.raises(ConflictError, match=refusal):
                await preset_referees(name="relay", action="rename")
            with pytest.raises(ConflictError, match=refusal):
                await rename_preset(name="relay", new_name="status")

    asyncio.run(run())


def test_a_displaced_preset_is_deleted_and_the_seed_s_stays(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            meta = instance.app.tool_meta.store
            await store_preset_body("relay", "weather")
            await meta.merge_meta("relay", patch={"display_name": "Mine"})
            _register_seed()
            await _rebuild()

            await delete_preset(name="relay~1")

            with pytest.raises(PresetNotFoundError):
                await instance.app.presets.store.get_preset("relay~1")
            assert await meta.get_meta("relay~1") is None
            assert instance.app.preset_manager.is_registered("relay")

    asyncio.run(run())
