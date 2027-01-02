"""A preset version without a branch the active one has is refused while a preset, a hook or a schedule uses it.

At the save, its dry run and the rollback alike: a 409 naming who uses it, the active version and the branch kept.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from tai42_skeleton.app import instance
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.presets.read import preset_referees
from tai42_skeleton.operations.presets.validate import validate_version
from tai42_skeleton.operations.presets.versions import rollback_preset, save_version

from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.served_holders import serve_hook, serve_schedule, serve_states
from .conftest import _create, _manifest, _preset

_NAMES_THE_BRANCH = {"plan": {"steps": [{"id": "s1", "tool": "p_exta"}]}}


async def _p_with_a_branch_from_version_2() -> None:
    await _create("p", fixed_kwargs={"units": "good"})
    await save_version(name="p", extensions=[["exta"]])


async def _preset_uses_it(monkeypatch: pytest.MonkeyPatch) -> str:
    await _create("q", base_tool="plan_tool", fixed_kwargs={"plan": {"refs": ["p_exta"]}})
    return "preset 'q' composes 'p_exta'"


async def _hook_uses_it(monkeypatch: pytest.MonkeyPatch) -> str:
    serve_hook(monkeypatch, "p_exta", {})
    return "hook 'relay-hook' targets 'p_exta'"


async def _hook_arguments_use_it(monkeypatch: pytest.MonkeyPatch) -> str:
    serve_hook(monkeypatch, "plan_tool", _NAMES_THE_BRANCH)
    return "hook 'relay-hook' names 'p_exta' at tool_kwargs > step 's1'"


async def _schedule_uses_it(monkeypatch: pytest.MonkeyPatch) -> str:
    serve_schedule(monkeypatch, "p_exta", {})
    return "schedule 'nightly' fires 'p_exta'"


async def _schedule_arguments_use_it(monkeypatch: pytest.MonkeyPatch) -> str:
    serve_schedule(monkeypatch, "plan_tool", _NAMES_THE_BRANCH)
    return "schedule 'nightly' names 'p_exta' at tool_kwargs > step 's1'"


async def _facet_save() -> object:
    return await instance.app.presets.save_version("p", extensions=[])


@pytest.mark.usefixtures("versioning_pg", "admin_caller")
@pytest.mark.parametrize(
    "use",
    [
        pytest.param(_preset_uses_it, id="preset"),
        pytest.param(_hook_uses_it, id="hook"),
        pytest.param(_hook_arguments_use_it, id="hook-arguments"),
        pytest.param(_schedule_uses_it, id="schedule"),
        pytest.param(_schedule_arguments_use_it, id="schedule-arguments"),
    ],
)
def test_a_version_without_a_branch_still_used_is_refused_at_every_door(
    monkeypatch: pytest.MonkeyPatch, use: Callable[[pytest.MonkeyPatch], Awaitable[str]]
) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _p_with_a_branch_from_version_2()
            summary = await use(monkeypatch)
            told = f"held by:\n- {summary}\nremove those references first"
            not_saved = f"preset 'p' cannot be saved — the new version drops 'p_exta' — {told}"

            with pytest.raises(ConflictError) as saved:
                await save_version(name="p", extensions=[])
            assert saved.value.message == not_saved
            with pytest.raises(ConflictError) as saved_in_process:
                await _facet_save()
            assert saved_in_process.value.message == not_saved
            verdict = await validate_version(name="p", extensions=[])
            assert (verdict["valid"], verdict["error"]) == (False, not_saved)
            with pytest.raises(ConflictError) as rolled_back:
                await rollback_preset(name="p", version=1)
            assert rolled_back.value.message == (
                f"preset 'p' cannot be rolled back to version 1 — that version drops 'p_exta' — {told}"
            )

            assert (await instance.app.presets.store.get_preset("p")).active_version == 2
            assert await instance.app.tools.has_tool("p_exta")

    asyncio.run(run())


@pytest.mark.usefixtures("versioning_pg", "admin_caller")
def test_a_branch_nothing_uses_is_dropped_while_the_preset_and_its_other_branch_are_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p", extensions=[["exta"], ["extb"]])
            await _create("q", base_tool="plan_tool", fixed_kwargs={"plan": {"refs": ["p", "p_exta"]}})
            serve_hook(monkeypatch, "p", {})

            await save_version(name="p", extensions=[["exta"]])

            assert await instance.app.tools.has_tool("p_exta")
            assert not await instance.app.tools.has_tool("p_extb")

    asyncio.run(run())


@pytest.mark.usefixtures("versioning_pg", "admin_caller")
def test_a_stored_state_record_of_the_branch_does_not_refuse_the_save(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _p_with_a_branch_from_version_2()
            serve_states(monkeypatch, "p_exta", records=2, waiting=[])
            held = await preset_referees(name="p", action="delete")
            assert [holder["summary"] for holder in held["holders"]] == ["2 state records under target tool/p_exta"]

            await save_version(name="p", extensions=[])

            assert not await instance.app.tools.has_tool("p_exta")

    asyncio.run(run())


@pytest.mark.usefixtures("versioning_pg", "ownership_gate_on")
def test_a_user_of_the_branch_the_caller_may_not_read_is_told_as_a_count() -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _preset("alice", "p", share_with=["bob"])
            await _preset("bob", "bobs-own", "p_exta")

            with bound_caller_identity("alice"), pytest.raises(ConflictError) as refused:
                await save_version(name="p", extensions=[])
            assert refused.value.message == (
                "preset 'p' cannot be saved — the new version drops 'p_exta' — held by:\n"
                "- preset: 1 you may not read\n"
                "ask their owners to remove those references first"
            )
            extra: Any = refused.value.extra
            assert "bob" not in repr(extra)

    asyncio.run(run())
