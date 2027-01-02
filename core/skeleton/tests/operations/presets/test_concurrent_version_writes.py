"""Two writes of one preset at once: a version goes live only over the version it was checked over, the undo of a
version that could not be bound leaves a later one as it is, and this worker's clients are told of each rebind."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.app import instance
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.operations.errors import ConflictError, NotFoundError
from tai42_skeleton.operations.presets import fanout
from tai42_skeleton.operations.presets import versions as version_doors
from tai42_skeleton.operations.presets.create import create_preset
from tai42_skeleton.operations.presets.read import list_versions
from tai42_skeleton.operations.presets.validate import validate_version
from tai42_skeleton.operations.presets.versions import rollback_preset, save_version

from ..._fakes.client_sessions import StalledSession
from ...connectors.conftest import form_descriptor, install
from ...tools._fake_states_facet import rows_binding, rows_states
from .conftest import _create, _manifest, preset_stored, stored_by_a_sibling, take_after_the_check

pytestmark = pytest.mark.usefixtures("versioning_pg")


async def _active() -> tuple[int, dict[str, Any]]:
    store = instance.app.presets.store
    return (await store.get_preset("p")).active_version, (await store.get_active_body("p")).fixed_kwargs


def _before_the_write(monkeypatch: pytest.MonkeyPatch, act: Callable[[], Awaitable[Any]]) -> None:
    """Let ``act`` run between a write's check and its store transaction."""
    store = type(instance.app.versioning.store)
    transaction = store.transaction

    @asynccontextmanager
    async def after_the_act(self: Any) -> AsyncIterator[Any]:
        monkeypatch.setattr(store, "transaction", transaction)
        await act()
        async with transaction(self) as tx:
            yield tx

    monkeypatch.setattr(store, "transaction", after_the_act)


async def _another_save() -> None:
    await instance.app.presets.store.save_version("p", fixed_kwargs={"units": "other"})


def _told(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """What the preset ``p`` lists here at each notice this worker's clients get."""
    told: list[list[str]] = []

    async def emit(kind: str) -> None:
        assert kind == "tool"
        told.append(sorted(set(await instance.app.tools.get_tools()) & {"p", "p_exta"}))

    monkeypatch.setattr(instance.app, "emit_list_changed", emit)
    return told


async def _save() -> Any:
    return await save_version(name="p", description="new")


async def _rollback() -> Any:
    return await rollback_preset(name="p", version=1)


@pytest.mark.parametrize("write", [_save, _rollback])
async def test_a_write_over_a_version_replaced_since_its_check_is_a_conflict(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[], Awaitable[Any]]
) -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", fixed_kwargs={"units": "v"})
        await save_version(name="p", fixed_kwargs={"units": "w"})
        _before_the_write(monkeypatch, _another_save)
        told = _told(monkeypatch)
        with pytest.raises(ConflictError, match="'p'"):
            await write()
        assert await _active() == (3, {"units": "other"})
        assert len(await list_versions(name="p")) == 3
        assert told == []


def _failing_reload(monkeypatch: pytest.MonkeyPatch, *, meanwhile: bool) -> None:
    async def reload(_self: Any, _name: str) -> None:
        if meanwhile:
            await instance.app.presets.store.save_version("p", fixed_kwargs={"units": "later"})
        raise RuntimeError("could not bind")

    monkeypatch.setattr(type(instance.app.preset_manager), "reload", reload)


@pytest.mark.parametrize("write", [_save, _rollback])
async def test_the_undo_of_a_version_that_could_not_be_bound_restores_the_one_before(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[], Awaitable[Any]]
) -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", fixed_kwargs={"units": "v"})
        await save_version(name="p", fixed_kwargs={"units": "w"})
        told = _told(monkeypatch)
        with monkeypatch.context() as patched:
            _failing_reload(patched, meanwhile=False)
            with pytest.raises(RuntimeError, match="could not bind"):
                await write()
        assert await _active() == (2, {"units": "w"})
        assert told == [["p"]]


@pytest.mark.parametrize("write", [_save, _rollback])
async def test_the_undo_never_removes_a_later_version(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[], Awaitable[Any]]
) -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", fixed_kwargs={"units": "v"})
        await save_version(name="p", fixed_kwargs={"units": "w"})
        with monkeypatch.context() as patched:
            _failing_reload(patched, meanwhile=True)
            with pytest.raises(RuntimeError, match="could not bind"):
                await write()
        assert (await _active())[1] == {"units": "later"}


async def _save_a_value() -> Any:
    return await save_version(name="p", fixed_kwargs={"units": "x"})


async def _save_no_branch() -> Any:
    return await save_version(name="p", extensions=[])


@pytest.mark.parametrize("write", [_save_no_branch, _rollback])
async def test_the_clients_are_told_a_tool_is_gone_that_another_change_brought_during_the_write(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[], Awaitable[Any]]
) -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p")
        # Another worker's version, active in the store and not yet bound here.
        await instance.app.presets.store.save_version("p", extensions=[["exta"]])

        async def its_fan_out() -> None:
            await instance.app.admin.run_tool_reload("preset", "reload", "p")

        told = _told(monkeypatch)
        _before_the_write(monkeypatch, its_fan_out)
        await write()
        assert told == [["p", "p_exta"], ["p"]]


async def _save_a_branch() -> Any:
    return await save_version(name="p", extensions=[["exta"]])


@pytest.mark.parametrize("write", [_save_a_branch, _rollback])
async def test_a_stored_write_answers_and_fans_out_while_another_change_takes_its_branch_away(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[], Awaitable[Any]]
) -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", extensions=[["exta"]] if write is _rollback else [])
        if write is _rollback:
            await save_version(name="p", extensions=[])
        landed: list[str] = []

        # The other change lands once the write is bound, at its notice.
        async def emit(_kind: str) -> None:
            if not landed:
                landed.append("p")
                await instance.app.presets.store.save_version("p", extensions=[])
                await instance.app.admin.run_tool_reload("preset", "reload", "p")

        fanned_out: list[str] = []
        fan_out = fanout._fanout_reload

        async def spy(name: str, census: Any) -> Any:
            fanned_out.append(name)
            return await fan_out(name, census)

        monkeypatch.setattr(instance.app, "emit_list_changed", emit)
        monkeypatch.setattr(fanout, "_fanout_reload", spy)
        await write()
        assert landed == fanned_out == ["p"]
        assert not await instance.app.tools.has_tool("p_exta")


@pytest.mark.parametrize("write", [_save_a_value, _rollback])
async def test_a_write_of_a_preset_deleted_before_its_rebind_is_not_found(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[], Awaitable[Any]]
) -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", fixed_kwargs={"units": "v"})
        await save_version(name="p", fixed_kwargs={"units": "w"})
        manager = type(instance.app.preset_manager)
        bind = manager.reload

        async def after_a_delete(self: Any, name: str) -> None:
            await instance.app.presets.store.soft_delete(name)
            await bind(self, name)

        told = _told(monkeypatch)
        monkeypatch.setattr(manager, "reload", after_a_delete)
        with pytest.raises(NotFoundError, match=r"^preset 'p' not found$"):
            await write()
        assert told == [["p"]]


async def test_a_rollback_whose_branch_name_was_taken_since_is_a_conflict() -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", extensions=[["exta"]])
        await save_version(name="p", extensions=[])
        await _create("p_exta")
        with pytest.raises(ConflictError, match=r"^p_exta is taken by preset p_exta$"):
            await rollback_preset(name="p", version=1)
        assert (await _active())[0] == 2


@pytest.mark.parametrize("write", [_save_a_branch, _rollback])
async def test_a_write_whose_branch_name_was_taken_since_its_check_is_undone_as_a_conflict(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[], Awaitable[Any]]
) -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", extensions=[["exta"]])
        await save_version(name="p", extensions=[])
        take_after_the_check(monkeypatch, version_doors, "p_exta")
        with pytest.raises(ConflictError, match=r"^p_exta is taken by preset p_exta$"):
            await write()
        assert (await _active())[0] == 2
        assert instance.app.preset_manager.active_version("p") == 2
        assert instance.app._tool_binding.name_holder("p_exta") == "preset p_exta"


@pytest.mark.parametrize("write", [_save_a_branch, _rollback])
async def test_a_write_whose_branch_name_another_worker_took_since_its_check_is_a_conflict(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[], Awaitable[Any]]
) -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", extensions=[["exta"]])
        await save_version(name="p", extensions=[])
        take_after_the_check(monkeypatch, version_doors, "p_exta", bound=False)
        with pytest.raises(ConflictError, match=r"^p_exta is taken by preset p_exta$"):
            await write()
        assert (await _active())[0] == 2
        assert instance.app.preset_manager.active_version("p") == 2
        assert await preset_stored("p_exta")
        assert instance.app._tool_binding.name_holder("p_exta") is None


@pytest.mark.parametrize("write", [_save_a_branch, _rollback])
async def test_a_write_is_a_conflict_where_a_sibling_stores_a_branch_this_worker_holds_from_a_replaced_version(
    write: Callable[[], Awaitable[Any]],
) -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", extensions=[["exta"]])
        # Another worker's version and its preset under the freed name, neither applied here.
        await instance.app.presets.store.save_version("p", extensions=[])
        await stored_by_a_sibling("p_exta")
        await instance.app.tool_meta.store.merge_meta("p_exta", patch={"display_name": "Taker"})
        assert instance.app._tool_binding.name_holder("p_exta") == "preset p"
        with pytest.raises(ConflictError, match=r"^p_exta is taken by preset p_exta$"):
            await write()
        assert (await _active())[0] == 2
        assert instance.app.preset_manager.active_version("p") == 1
        row = await instance.app.tool_meta.store.get_meta("p_exta")
        assert row is not None
        assert row.display_name == "Taker"


@pytest.mark.parametrize(("write", "version"), [(_save, 3), (_rollback, 1)])
async def test_a_write_keeps_a_branch_of_the_version_it_replaces_that_a_sibling_stored_a_preset_under(
    write: Callable[[], Awaitable[Any]], version: int
) -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", extensions=[["exta"]])
        await save_version(name="p", description="two")
        # A sibling's preset under the branch, conflicted by it wherever ``p`` binds: the state a seed
        # made while the extension was out, or a restore, leaves.
        await stored_by_a_sibling("p_exta")
        await instance.app.tool_meta.store.merge_meta("p_exta", patch={"display_name": "Taker"})
        assert instance.app._tool_binding.name_holder("p_exta") == "preset p"
        await write()
        assert (await _active())[0] == version
        assert instance.app.preset_manager.active_version("p") == version
        assert instance.app._tool_binding.name_holder("p_exta") == "preset p"
        row = await instance.app.tool_meta.store.get_meta("p_exta")
        assert row is not None
        assert row.display_name == "Taker"


@pytest.mark.parametrize(("write", "version"), [(_save, 3), (_rollback, 1)])
@pytest.mark.parametrize("held", ["p", "p_exta"])
async def test_a_write_keeps_a_name_of_its_record_a_connector_stands_under(
    write: Callable[[], Awaitable[Any]], version: int, held: str
) -> None:
    with registry.registrations_fresh():
        async with instance.app.app_context(_manifest()):
            await _create("p", extensions=[["exta"]])
            await save_version(name="p", description="two")
            # The connector and the preset each under its own name: the state a module's seed or a restore
            # leaves, which no door asks the connectors' names for.
            install(form_descriptor(held, "api"))
            assert await validate_version(name="p", description="new") == {"valid": True, "error": None}
            await write()
            assert (await _active())[0] == version
            assert instance.app.preset_manager.active_version("p") == version
            assert instance.app._tool_binding.name_holder("p_exta") == "preset p"


async def test_a_rollback_while_a_client_reads_nothing_keeps_the_template_its_version_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = rows_states(attached=False)
    async with instance.app.app_context(_manifest()):
        monkeypatch.setattr(type(instance.app), "states", property(lambda _self: states))
        await create_preset(
            name="p",
            base_tool="weather",
            description="one",
            fixed_kwargs={},
            extensions=[],
            output_schema=None,
            state_binding=rows_binding(templates=["rows-view"]),
        )
        await save_version(name="p", description="two", state_binding=None)
        states._attached["status"].clear()
        stalled = StalledSession()
        instance.app._session_registry.track(stalled)
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await _rollback()
        assert (await _active())[0] == 1
        assert states._attached == {"status": ["rows-view"]}
