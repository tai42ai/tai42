"""The fields of a preset's record on a read: its state binding, and the name it lost to another."""

from __future__ import annotations

import pytest
from tai42_contract.media_formats import ConversionLine
from tai42_contract.presets import PresetBody
from tai42_contract.states.binding import StateBinding

from tai42_skeleton.app import instance
from tai42_skeleton.operations.presets.create import create_preset
from tai42_skeleton.operations.presets.read import get_preset, list_presets
from tai42_skeleton.operations.presets.versions import save_version
from tai42_skeleton.operations.response_models.presets import PresetRecordView

from ..._fakes.binding_save_seam import admit_every_state
from ..._fakes.preset_ownership import DEPLOYMENT_PRESET_FIELDS
from .conftest import _create, _manifest

pytestmark = pytest.mark.usefixtures("versioning_pg")

_BINDING = StateBinding.model_validate({"states": [{"state": "status", "subject_expr": {"content": ".x"}}]})


async def _row(name: str) -> dict:
    return next(row for row in await list_presets() if row["name"] == name)


async def test_a_read_shows_the_state_binding_of_the_active_body(monkeypatch: pytest.MonkeyPatch) -> None:
    admit_every_state(monkeypatch)
    async with instance.app.app_context(_manifest()):
        await _create("p")
        assert (await get_preset(name="p"))["state_binding"] is None
        await save_version(name="p", state_binding=_BINDING)
        shown = _BINDING.model_dump(mode="json")
        assert (await get_preset(name="p"))["state_binding"] == shown
        assert (await _row("p"))["state_binding"] == shown
        assert PresetRecordView.model_validate(await _row("p")).state_binding == _BINDING


async def test_a_create_answers_the_state_binding_it_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    admit_every_state(monkeypatch)
    async with instance.app.app_context(_manifest()):
        created = await create_preset(
            name="p",
            base_tool="weather",
            description="d",
            fixed_kwargs={},
            extensions=[],
            output_schema=None,
            state_binding=_BINDING,
        )
        assert created["state_binding"] == _BINDING.model_dump(mode="json")
        assert created["displaced_from"] is None


async def test_a_create_answers_the_row_the_list_shows() -> None:
    async with instance.app.app_context(_manifest()):
        created = await create_preset(
            name="p", base_tool="weather", description="d", fixed_kwargs={}, extensions=[["exta"]], output_schema=None
        )
        assert {field: value for field, value in created.items() if field != "fanout"} == await _row("p")


async def test_a_read_names_the_name_a_record_lost_and_null_on_any_other() -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p")
        body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[])
        await instance.app.versioning.store.create(
            "preset", "weather", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
        )
        await instance.app.preset_manager.rehydrate()
        assert (await get_preset(name="weather"))["displaced_from"] == "weather"
        assert (await _row("weather"))["displaced_from"] == "weather"
        assert (await get_preset(name="p"))["displaced_from"] is None


async def test_every_view_gives_the_conversions_as_a_list() -> None:
    line = ConversionLine(from_format="application/pdf", to_format="text/plain")
    async with instance.app.app_context(_manifest()):
        for name, conversions in (("p", [line]), ("q", None)):
            created = await create_preset(
                name=name,
                base_tool="weather",
                description="d",
                fixed_kwargs={},
                extensions=[],
                output_schema=None,
                conversions=conversions,
            )
            shown = [line.model_dump(mode="json")] if conversions else []
            assert created["conversions"] == shown
            assert (await get_preset(name=name))["conversions"] == shown
            assert (await _row(name))["conversions"] == shown
