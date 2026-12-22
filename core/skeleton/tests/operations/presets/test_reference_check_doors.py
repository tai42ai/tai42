"""Oracles for the write doors' reference check over a stored kwargs blob.

Each write door hands the names it stores — its own head reference and every name the
blob composes through a base's ``tool_refs`` extractor — to the one check; a miss is a 400
naming each unresolved reference, an extractor fault a 500, and a refused write stores
nothing.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.manifest import ApiToolsConfig
from tai42_contract.presets import PresetBody, PresetSeed
from tests._fakes.served_routes import routes_serving_every_operation_of

from tai42_skeleton.app import instance
from tai42_skeleton.app.bus import FleetResult
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import (
    BadRequestError,
    ConflictError,
    OperationFailedError,
    OperationRegistry,
    operation_metadata_of,
)
from tai42_skeleton.operations import hooks as hooks_ops
from tai42_skeleton.operations import presets as preset_ops
from tai42_skeleton.operations import schedules as schedules_ops
from tai42_skeleton.operations.presets.create import CreateCrossReferences, PresetSeedRefusedError
from tai42_skeleton.operations.presets.views import _create_response
from tai42_skeleton.operations.projection import project_operations
from tai42_skeleton.operations.reference_graph import (
    STORED_PRESET_UNREADABLE,
    ReferenceShapeError,
    kwargs_references,
)

from ..._fakes.preset_ownership import DEPLOYMENT_PRESET, store_preset_body
from .conftest import _create, preset_stored

pytestmark = pytest.mark.usefixtures("door_context", "access_control_off")

_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [
        {
            "title": "fx",
            "module": "tests.presets._fixtures",
            "include": ["weather", "echo", "plan_tool", "plan_payload_tool", "boom_tool"],
        },
        {
            "title": "refs",
            "module": "tests.presets._ref_fixtures",
            "include": [
                "sited_refs_tool",
                "str_refs_tool",
                "keyerror_refs_tool",
                "shape_refs_tool",
                "strict_refs_tool",
            ],
        },
        {
            "title": "sched",
            "module": "tests.app._fixtures.schedule_tools",
            "include": [
                "backend_list_schedules",
                "backend_get_schedule",
                "backend_delete_schedule",
                "backend_export_schedules",
            ],
        },
    ],
}


def _manifest() -> Manifest:
    return Manifest.model_validate(_MANIFEST)


async def _register_hook(tool: str, tool_kwargs: dict[str, Any]) -> dict[str, Any]:
    return await hooks_ops.register_hook(
        name="h", topic="events", target_kind="tool", target_name=tool, tool_kwargs=tool_kwargs
    )


async def _hook_names(mgr: InMemoryHooksManager) -> list[str]:
    return sorted(await mgr.list_hooks())


async def _save(name: str, fixed_kwargs: dict[str, Any]) -> dict[str, Any]:
    return await preset_ops.save_version(
        name=name,
        fixed_kwargs=fixed_kwargs,
        extensions=None,
        output_schema=None,
        output_schema_provided=False,
        description=None,
    )


def _nested_plan(levels: int) -> dict[str, Any]:
    node: dict[str, Any] = {"plan": {"refs": []}}
    for _ in range(levels):
        node = {"plan": {"steps": [{"id": "a", "tool": "plan_tool", "tool_kwargs": node}]}}
    return node


# -- a declared extractor's entries at the preset doors ----------------------------------

_TWO_MISSES = (
    "composed tool 'ghost' at step 'a' is not a registered tool\ncomposed tool 'absent' is not a registered tool"
)


def test_create_names_every_unresolved_composed_tool(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            with pytest.raises(BadRequestError) as caught:
                await _create("p", base_tool="sited_refs_tool")
            assert caught.value.message == _TWO_MISSES
            assert not await preset_stored("p")
            verdict = await preset_ops.validate_preset(name="p", base_tool="sited_refs_tool", description="d")
            assert verdict["valid"] is False
            assert verdict["error"] == _TWO_MISSES

    asyncio.run(run())


_PLAN_MISSES = {"plan": {"refs": ["absent"], "steps": [{"id": "a", "tool": "ghost"}]}}
_PLAN_MISS_TEXT = (
    "composed tool 'absent' is not a registered tool\ncomposed tool 'ghost' at step 'a' is not a registered tool"
)


def test_save_version_and_validate_refuse_an_unresolved_composed_tool(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p", base_tool="plan_tool", fixed_kwargs={"plan": {"refs": ["echo"]}})
            with pytest.raises(BadRequestError) as caught:
                await _save("p", _PLAN_MISSES)
            assert caught.value.message == _PLAN_MISS_TEXT
            assert [row["version"] for row in await preset_ops.list_versions(name="p")] == [1]
            verdict = await preset_ops.validate_preset(name="p", fixed_kwargs=_PLAN_MISSES)
            assert verdict == {"valid": False, "error": _PLAN_MISS_TEXT}

    asyncio.run(run())


def test_rollback_refuses_a_version_whose_composed_tool_is_gone(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p", base_tool="plan_tool", fixed_kwargs={"plan": {"refs": ["echo"]}})
            await _save("p", {"plan": {"refs": ["weather"]}})
            store = instance.app.presets.store
            real_get_version = store.get_version

            async def gone_since(self: Any, name: str, version: int) -> Any:
                row = await real_get_version(name, version)
                body = PresetBody.model_validate(row.body)
                return SimpleNamespace(body=body.model_copy(update={"fixed_kwargs": _PLAN_MISSES}).model_dump())

            with monkeypatch.context() as patched:
                patched.setattr(type(store), "get_version", gone_since)
                with pytest.raises(BadRequestError) as caught:
                    await preset_ops.rollback_preset(name="p", version=1)
            assert caught.value.message == _PLAN_MISS_TEXT
            assert (await store.get_preset("p")).active_version == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    ("base", "error"),
    [
        (
            "str_refs_tool",
            "tool_refs extractor of base tool 'str_refs_tool' returned a str entry, not a ComposedToolRef",
        ),
        ("keyerror_refs_tool", "tool_refs extractor of base tool 'keyerror_refs_tool' raised KeyError"),
        ("boom_tool", "tool_refs extractor of base tool 'boom_tool' raised RuntimeError"),
    ],
)
def test_a_broken_extractor_is_a_500_storing_nothing(versioning_pg, caplog, base: str, error: str) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            with caplog.at_level(logging.ERROR), pytest.raises(OperationFailedError) as caught:
                await _create("p", base_tool=base)
            assert caught.value.message == error
            assert not await preset_stored("p")
            faults = [r for r in caplog.records if r.levelno == logging.ERROR and r.getMessage() == error]
            assert len(faults) == 1
            with pytest.raises(OperationFailedError, match=f"^{error}$"):
                await preset_ops.validate_preset(name="p", base_tool=base, description="d")

    asyncio.run(run())


def test_a_raising_extractor_logs_its_traceback(versioning_pg, caplog) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            with caplog.at_level(logging.ERROR), pytest.raises(OperationFailedError):
                await _create("p", base_tool="boom_tool")
            (record,) = [r for r in caplog.records if r.levelno == logging.ERROR]
            assert record.exc_info is not None
            assert "refs extractor kaput" in logging.Formatter().format(record)

    asyncio.run(run())


def test_an_extractor_value_error_is_a_400(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            with pytest.raises(BadRequestError, match=r"^plan must be a list$"):
                await _create("p", base_tool="shape_refs_tool")
            assert not await preset_stored("p")
            verdict = await preset_ops.validate_preset(name="p", base_tool="shape_refs_tool", description="d")
            assert verdict == {"valid": False, "error": "plan must be a list"}

    asyncio.run(run())


def test_the_write_validator_answers_before_the_extractor_is_called(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            # The module's tools register against the booted manifest, which names it.
            from tests.presets import _ref_fixtures

            async def validator(name: str, body: Any) -> list[str]:
                return [] if isinstance(body.fixed_kwargs.get("plan", {}), dict) else ["plan must be an object"]

            instance.app.presets.register_write_validator("strict_refs_tool", validator)
            _ref_fixtures.strict_refs_calls.clear()
            with pytest.raises(BadRequestError, match=r"^plan must be an object$"):
                await _create("p", base_tool="strict_refs_tool", fixed_kwargs={"plan": "x"})
            verdict = await preset_ops.validate_preset(
                name="p", base_tool="strict_refs_tool", description="d", fixed_kwargs={"plan": "x"}
            )
            assert verdict == {"valid": False, "error": "plan must be an object"}
            await _create("p", base_tool="strict_refs_tool", fixed_kwargs={"plan": {"refs": ["echo"]}})
            _ref_fixtures.strict_refs_calls.clear()
            with pytest.raises(BadRequestError, match=r"^plan must be an object$"):
                await _save("p", {"plan": "x"})
            assert _ref_fixtures.strict_refs_calls == []

    asyncio.run(run())


# -- a plain tool's kwargs --------------------------------------------------------------


def test_a_plain_tool_preset_carrying_tool_names_is_not_walked(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await store_preset_body("plainish", "weather", {"tool_names": ["ghost"]})
            rows = {row["name"]: row for row in await preset_ops.list_presets()}
            assert rows["plainish"]["uses"] == []

    asyncio.run(run())


# -- chained sites -----------------------------------------------------------------------


def _three_deep(tool: str) -> dict[str, Any]:
    inner = {"plan": {"steps": [{"id": "fetch", "tool": tool}]}}
    mid = {"plan": {"steps": [{"id": "mid", "tool": "plan_tool", "tool_kwargs": inner}]}}
    return {"plan": {"steps": [{"id": "outer", "tool": "plan_tool", "tool_kwargs": mid}]}}


def test_sites_chain_through_nested_steps(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            with pytest.raises(BadRequestError) as caught:
                await _create("p", base_tool="plan_tool", fixed_kwargs=_three_deep("ghost"))
            assert caught.value.message == (
                "composed tool 'ghost' at step 'outer' > tool_kwargs > step 'mid' > tool_kwargs > step 'fetch' "
                "is not a registered tool"
            )
            assert not await preset_stored("p")

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_a_stored_preset_named_deep_inside_a_body_is_held(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._rename_referee_registry.reset()
            await _create("leaf")
            await _create("holder_refs", base_tool="plan_tool", fixed_kwargs={"plan": {"refs": ["leaf"]}})
            await _create("holder_deep", base_tool="plan_tool", fixed_kwargs=_three_deep("leaf"))
            rows = {row["name"]: row for row in await preset_ops.list_presets()}
            assert rows["leaf"]["used_by"] == ["holder_deep", "holder_refs"]
            with pytest.raises(ConflictError) as caught:
                await preset_ops.rename_preset(name="leaf", new_name="leaf2")
            holders = cast("list[dict[str, Any]]", caught.value.extra["holders"])
            assert [holder["name"] for holder in holders] == ["holder_deep", "holder_refs"]

    asyncio.run(run())


def test_a_walk_deeper_than_the_limit_is_a_400(versioning_pg, hooks_manager) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            with pytest.raises(BadRequestError) as caught:
                await _register_hook("plan_tool", _nested_plan(33))
            assert caught.value.message.endswith("nests more than 32 levels deep")
            assert await _hook_names(hooks_manager) == []

    asyncio.run(run())


def test_a_self_holding_blob_is_refused_and_returns(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            steps: list[dict[str, Any]] = []
            blob: dict[str, Any] = {"plan": {"steps": steps}}
            steps.append({"id": "a", "tool": "plan_tool", "tool_kwargs": blob})
            with pytest.raises(ReferenceShapeError, match=r"nests more than 32 levels deep$"):
                await kwargs_references("plan_tool", blob, "fixed_kwargs")

    asyncio.run(run())


# -- the hook and schedule doors over every target kind ----------------------------------

_EXTRACTOR_CASES = [
    (
        {"plan": {"steps": [{"id": "fetch", "tool": "ghost"}]}},
        "composed tool 'ghost' at tool_kwargs > step 'fetch' is not a registered tool",
    ),
    ({"plan": "x"}, "at tool_kwargs: plan must be an object; got str"),
]


@pytest.mark.parametrize(("tool_kwargs", "error"), _EXTRACTOR_CASES)
def test_the_hook_and_schedule_doors_read_an_extractor_target(
    versioning_pg, hooks_manager, scheduled, tool_kwargs, error
) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            with pytest.raises(BadRequestError) as caught:
                await _register_hook("plan_tool", tool_kwargs)
            assert caught.value.message == error
            with pytest.raises(BadRequestError) as caught:
                await schedules_ops.create_schedule("tool", "plan_tool", tool_kwargs)
            assert caught.value.message == error
            assert await _hook_names(hooks_manager) == []
            assert scheduled == []

    asyncio.run(run())


def test_the_hook_and_schedule_doors_refuse_an_unknown_tool(versioning_pg, hooks_manager, scheduled) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            with pytest.raises(BadRequestError, match=r"^hook tool 'ghost' is not a registered tool$"):
                await _register_hook("ghost", {})
            with pytest.raises(BadRequestError, match=r"^scheduled tool 'ghost' is not a registered tool$"):
                await schedules_ops.create_schedule("tool", "ghost", {})
            assert await _hook_names(hooks_manager) == []
            assert scheduled == []

    asyncio.run(run())


def test_a_plain_tool_target_reads_no_kwargs(versioning_pg, hooks_manager, scheduled) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            blob = {"tool_names": ["ghost"], "presets": [{"base_tool": "ghost"}]}
            assert (await _register_hook("echo", blob))["registered"] is True
            await schedules_ops.create_schedule("tool", "echo", blob)
            assert scheduled == ["echo"]

    asyncio.run(run())


def test_an_authored_input_preset_reads_no_kwargs(versioning_pg, hooks_manager, scheduled) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await preset_ops.create_preset(
                name="plan_inp",
                base_tool="plan_payload_tool",
                description="d",
                fixed_kwargs={},
                extensions=[],
                output_schema=None,
                input_schema={"type": "object", "properties": {"plan": {"type": "string"}}},
            )
            assert (await _register_hook("plan_inp", {"plan": "x"}))["registered"] is True
            await schedules_ops.create_schedule("tool", "plan_inp", {"plan": "x"})
            assert scheduled == ["plan_inp"]

    asyncio.run(run())


def test_a_hook_naming_a_stored_preset_inside_its_kwargs_is_no_rename_holder(versioning_pg, hooks_manager) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._rename_referee_registry.reset()
            await _create("leaf")
            await _register_hook("plan_tool", {"plan": {"refs": ["leaf"]}})
            assert await _hook_names(hooks_manager) == ["h"]
            renamed = await preset_ops.rename_preset(name="leaf", new_name="leaf2")
            assert renamed["name"] == "leaf2"

    asyncio.run(run())


# -- the seed applier --------------------------------------------------------------------


def test_a_seed_composing_an_unserved_tool_is_refused(versioning_pg, serve_tools) -> None:
    seed = PresetSeed(
        name="seeded", description="d", base_tool="plan_tool", fixed_kwargs={"plan": {"refs": ["absent_tool"]}}
    )

    async def run_refused() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app.presets.register_seed(seed)
            with pytest.raises(PresetSeedRefusedError) as caught:
                await preset_ops.apply_preset_seeds()
            assert str(caught.value) == (
                "preset seed 'seeded' cannot be created: preset 'seeded' over base tool 'plan_tool' — "
                "composed tool 'absent_tool' is not a registered tool"
            )
            assert not await preset_stored("seeded")

    async def run_served() -> None:
        async with instance.app.app_context(_manifest()):
            serve_tools("absent_tool")
            instance.app.presets.register_seed(seed)
            await preset_ops.apply_preset_seeds()
            assert await preset_stored("seeded")

    asyncio.run(run_refused())
    asyncio.run(run_served())


# -- a stored body the walk cannot read --------------------------------------------------

_BAD_TEXT = "stored preset 'bad': plan must be an object; got str"
_BAD_EXTRA = {"code": STORED_PRESET_UNREADABLE, "preset": "bad"}


def test_a_malformed_stored_body_fails_every_read_that_walks_it(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("ok")
            await store_preset_body("bad", "plan_tool", {"plan": "x"})
            for read in (
                lambda: preset_ops.list_presets(),
                lambda: preset_ops.get_preset(name="bad"),
                lambda: preset_ops.preset_referees(name="ok", action="rename"),
                lambda: preset_ops.rename_preset(name="ok", new_name="ok2"),
                lambda: preset_ops.preset_referees(name="ok", action="delete"),
                lambda: preset_ops.delete_preset(name="ok"),
            ):
                with pytest.raises(OperationFailedError) as caught:
                    await read()
                assert caught.value.message == _BAD_TEXT
                assert caught.value.extra == _BAD_EXTRA
            assert instance.app.preset_manager.is_registered("ok")
            assert (await preset_ops.preset_referees(name="bad", action="delete"))["holders"] == []

    asyncio.run(run())


def test_the_projected_list_tool_answers_the_unreadable_row_as_a_tool_error(versioning_pg) -> None:
    class _Tools:
        def __init__(self) -> None:
            self.funcs: dict[str, Any] = {}

        def tool(self, *, force: bool, name: str, tags: Any, annotations: Any, meta: Any, tool_refs: Any) -> Any:
            def decorator(func: Any) -> Any:
                self.funcs[name] = func
                return func

            return decorator

    projected = SimpleNamespace(tools=_Tools())
    registry = OperationRegistry()
    registry.register(operation_metadata_of(preset_ops.list_presets))
    project_operations(
        projected, ApiToolsConfig(), registry=registry, routes=routes_serving_every_operation_of(registry)
    )

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await store_preset_body("bad", "plan_tool", {"plan": "x"})
            async with reload_gate.driving():
                with pytest.raises(ToolError, match=f"^{_BAD_TEXT}$"):
                    await projected.tools.funcs["list_presets"]()

    asyncio.run(run())


def test_a_stored_body_whose_extractor_raises_fails_the_listing(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await store_preset_body("bad", "boom_tool", {})
            with pytest.raises(OperationFailedError) as caught:
                await preset_ops.list_presets()
            assert (
                caught.value.message
                == "stored preset 'bad': tool_refs extractor of base tool 'boom_tool' raised RuntimeError"
            )
            assert caught.value.extra == _BAD_EXTRA

    asyncio.run(run())


def test_a_create_beside_a_malformed_stored_body_stores_nothing(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await store_preset_body("bad", "plan_tool", {"plan": "x"})
            for _ in range(2):
                with pytest.raises(OperationFailedError) as caught:
                    await _create("q")
                assert caught.value.message == _BAD_TEXT
                assert caught.value.extra == _BAD_EXTRA
                assert not await preset_stored("q")
            with pytest.raises(OperationFailedError, match=f"^{_BAD_TEXT}$"):
                await instance.app.presets.create("q", "weather", "d", {})
            assert not await preset_stored("q")

            instance.app.presets.register_seed(PresetSeed(name="seeded", description="d", base_tool="weather"))
            await preset_ops.apply_preset_seeds()
            assert await preset_stored("seeded")

            await preset_ops.delete_preset(name="bad")
            await preset_ops.list_presets()
            created = await _create_view("q")
            assert created["name"] == "q"

    asyncio.run(run())


@pytest.mark.parametrize("order", [("bad1", "bad2"), ("bad2", "bad1")])
def test_each_of_two_unreadable_bodies_deletes_past_the_other(versioning_pg, order: tuple[str, str]) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("ok")
            await store_preset_body("bad1", "plan_tool", {"plan": "x"})
            await store_preset_body("bad2", "plan_tool", {"plan": "y"})
            for culprit, read in (
                ("bad1", lambda: preset_ops.preset_referees(name="ok", action="delete")),
                ("bad1", lambda: preset_ops.delete_preset(name="ok")),
                ("bad1", lambda: preset_ops.preset_referees(name="ok", action="rename")),
                ("bad1", lambda: preset_ops.rename_preset(name="ok", new_name="ok2")),
                ("bad2", lambda: preset_ops.preset_referees(name="bad1", action="rename")),
                ("bad2", lambda: preset_ops.rename_preset(name="bad1", new_name="bad3")),
            ):
                with pytest.raises(OperationFailedError) as caught:
                    await read()
                assert caught.value.message == f"stored preset {culprit!r}: plan must be an object; got str"
                assert caught.value.extra == {"code": STORED_PRESET_UNREADABLE, "preset": culprit}

            first, second = order
            for name in (first, second):
                assert (await preset_ops.preset_referees(name=name, action="delete"))["holders"] == []
            await preset_ops.delete_preset(name=first)
            assert (await preset_ops.preset_referees(name=second, action="delete"))["holders"] == []
            await preset_ops.delete_preset(name=second)
            assert not await preset_stored(first)
            assert not await preset_stored(second)
            await preset_ops.delete_preset(name="ok")

    asyncio.run(run())


def test_an_unreadable_body_s_delete_is_refused_by_a_readable_composer_of_it(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await store_preset_body("bad1", "plan_tool", {"plan": "x"})
            await store_preset_body("bad2", "plan_tool", {"plan": "y"})
            await store_preset_body("comp", "plan_tool", {"plan": {"refs": ["bad1"]}})
            with pytest.raises(ConflictError) as caught:
                await preset_ops.delete_preset(name="bad1")
            assert caught.value.message == (
                "preset 'bad1' cannot be deleted — held by:\n- preset 'comp' composes 'bad1'\n"
                "remove those references first"
            )
            preview = await preset_ops.preset_referees(name="bad1", action="delete")
            assert [holder["name"] for holder in preview["holders"]] == ["comp"]
            assert await preset_stored("bad1")

    asyncio.run(run())


def test_a_quarantined_record_named_after_a_live_tool_deletes_beside_an_unreadable_body(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await store_preset_body("weather", "plan_tool", {"plan": {}})
            await store_preset_body("bad", "plan_tool", {"plan": "x"})
            await instance.app.preset_manager.rehydrate()
            assert instance.app.preset_manager.is_quarantined("weather")
            assert (await preset_ops.preset_referees(name="weather", action="delete"))["holders"] == []
            await preset_ops.delete_preset(name="weather")
            assert not await preset_stored("weather")

    asyncio.run(run())


async def _create_view(name: str) -> dict[str, Any]:
    return await preset_ops.create_preset(
        name=name, base_tool="weather", description="d", fixed_kwargs={}, extensions=[], output_schema=None
    )


def test_the_create_response_is_built_from_the_cross_references_handed_to_it(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            view = _create_response(
                "q",
                "weather",
                "d",
                [],
                None,
                None,
                input_map=None,
                output_map=None,
                active_version=1,
                ownership=DEPLOYMENT_PRESET,
                report=FleetResult(op="presets", reachable=True, results=[]),
                cross=CreateCrossReferences(uses=["a"], used_by=["b"]),
            )
            assert (view["uses"], view["used_by"]) == (["a"], ["b"])

    asyncio.run(run())
