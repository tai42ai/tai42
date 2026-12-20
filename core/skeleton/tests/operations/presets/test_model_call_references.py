"""The tools a saved model call names — its ``tools`` and the base tool of each of its ``presets`` — are references of
the preset: checked at its save, listed among its uses and held against a rename."""

from __future__ import annotations

from typing import Any, cast

import pytest

from tai42_skeleton.app import instance
from tai42_skeleton.operations import BadRequestError, ConflictError
from tai42_skeleton.operations import presets as preset_ops

from .conftest import _create, _manifest, preset_stored

pytestmark = pytest.mark.usefixtures("door_context", "access_control_off")


def _inline(base_tool: str, **fixed_kwargs: Any) -> dict[str, Any]:
    return {"name": "inline", "description": "d", "base_tool": base_tool, "fixed_kwargs": fixed_kwargs}


async def test_a_saved_model_call_naming_an_unregistered_tool_is_refused_at_each_place(versioning_pg: Any) -> None:
    async with instance.app.app_context(_manifest()):
        step = {"plan": {"steps": [{"id": "fetch", "tool": "ghost"}]}}
        with pytest.raises(BadRequestError) as caught:
            await _create(
                "p",
                base_tool="model_call",
                fixed_kwargs={
                    "tools": ["weather", "ghost"],
                    "presets": [_inline("absent"), _inline("plan_tool", **step)],
                },
            )
        assert caught.value.message == (
            "composed tool 'ghost' at tools[1] is not a registered tool\n"
            "composed tool 'absent' at presets[0] is not a registered tool\n"
            "composed tool 'ghost' at presets[1] > tool_kwargs > step 'fetch' is not a registered tool"
        )
        assert not await preset_stored("p")


@pytest.mark.parametrize(
    ("fixed_kwargs", "error"),
    [
        ({"tools": ["ghost"]}, "composed tool 'ghost' at tools[0] is not a registered tool"),
        ({"presets": [_inline("absent")]}, "composed tool 'absent' at presets[0] is not a registered tool"),
    ],
)
async def test_a_new_version_naming_an_unregistered_tool_is_refused(
    versioning_pg: Any, fixed_kwargs: dict[str, Any], error: str
) -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", base_tool="model_call", fixed_kwargs={"tools": ["weather"]})
        with pytest.raises(BadRequestError) as caught:
            await preset_ops.save_version(
                name="p",
                fixed_kwargs=fixed_kwargs,
                extensions=None,
                output_schema=None,
                output_schema_provided=False,
                description=None,
            )
        assert caught.value.message == error
        assert [row["version"] for row in await preset_ops.list_versions(name="p")] == [1]


async def test_a_pattern_and_all_readable_name_no_one_tool(versioning_pg: Any) -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", base_tool="model_call", fixed_kwargs={"tools": ["ghost_*"]})
        await _create("q", base_tool="model_call", fixed_kwargs={"tools": "all-readable"})
        rows = {row["name"]: row for row in await preset_ops.list_presets()}
        assert (rows["p"]["uses"], rows["q"]["uses"]) == ([], [])


async def test_a_malformed_tool_list_or_preset_is_a_value_free_400(versioning_pg: Any) -> None:
    async with instance.app.app_context(_manifest()):
        blob = {"plan": {"steps": [{"id": "a", "tool": "model_call", "tool_kwargs": {"presets": [{"name": "x"}]}}]}}
        with pytest.raises(BadRequestError) as caught:
            await _create("p", base_tool="plan_tool", fixed_kwargs=blob)
        assert caught.value.message == "at step 'a' > tool_kwargs: presets.0.base_tool: Field required"
        with pytest.raises(BadRequestError) as caught:
            await _create("p", base_tool="model_call", fixed_kwargs={"presets": [_inline("weather") | {"color": "c"}]})
        assert "unknown field presets.0.color" in caught.value.message
        assert not await preset_stored("p")


@pytest.mark.usefixtures("admin_caller")
async def test_a_preset_a_saved_model_call_names_is_held_against_a_rename(versioning_pg: Any) -> None:
    async with instance.app.app_context(_manifest()):
        instance.app._rename_referee_registry.reset()
        await _create("leaf")
        await _create("by_tools", base_tool="model_call", fixed_kwargs={"tools": ["leaf"]})
        await _create("by_preset", base_tool="model_call", fixed_kwargs={"presets": [_inline("leaf")]})
        rows = {row["name"]: row for row in await preset_ops.list_presets()}
        assert rows["leaf"]["used_by"] == ["by_preset", "by_tools"]
        with pytest.raises(ConflictError) as caught:
            await preset_ops.rename_preset(name="leaf", new_name="leaf2")
        holders = cast("list[dict[str, Any]]", caught.value.extra["holders"])
        assert [holder["name"] for holder in holders] == ["by_preset", "by_tools"]


@pytest.mark.usefixtures("admin_caller")
async def test_a_preset_a_saved_model_call_matches_only_by_a_pattern_is_renamed(versioning_pg: Any) -> None:
    async with instance.app.app_context(_manifest()):
        instance.app._rename_referee_registry.reset()
        await _create("leaf")
        await _create("matcher", base_tool="model_call", fixed_kwargs={"tools": ["lea*"]})
        await preset_ops.rename_preset(name="leaf", new_name="leaf2")
        assert not await preset_stored("leaf")
        assert await preset_stored("leaf2")
