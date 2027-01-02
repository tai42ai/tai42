"""What a new version stores of the fields sent: a field sent is the one stored, a field left out keeps the
active value, ``null`` clears, and a masked credential sent back stands for the stored one."""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp.tools import Tool
from tai42_contract.secrets import SECRET_PLACEHOLDER
from tai42_contract.states.binding import StateBinding

from tai42_skeleton.app import instance
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.presets.models import PresetVersionSave
from tai42_skeleton.operations.presets.read import get_preset
from tai42_skeleton.operations.presets.validate import validate_preset, validate_version
from tai42_skeleton.operations.presets.versions import save_version
from tai42_skeleton.operations.projection import _make_tool

from ..._fakes.binding_save_seam import admit_every_state
from .conftest import _create, _manifest

pytestmark = pytest.mark.usefixtures("versioning_pg")

_SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}}
_BINDING = {"states": [{"state": "status", "subject_expr": {"content": ".x"}}]}
_SECRET = "s3kr3t-literal"


async def _active(name: str) -> Any:
    return await instance.app.presets.store.get_active_body(name)


async def _call(op: Any, **arguments: Any) -> Any:
    """Run ``op`` as the tool a model calls, its arguments read against the tool's own schema."""
    return (await Tool.from_function(_make_tool(operation_metadata_of(op))).run(arguments)).structured_content


async def test_a_field_sent_to_the_tool_form_is_stored_and_one_left_out_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admit_every_state(monkeypatch)
    async with instance.app.app_context(_manifest()):
        await _create("p", fixed_kwargs={"units": "v"})
        await _call(save_version, name="p", output_schema=_SCHEMA, output_map="{answer: .}")
        await _call(save_version, name="p", state_binding=_BINDING)
        body = await _active("p")
        assert (body.output_schema, body.output_map) == (_SCHEMA, "{answer: .}")
        assert body.state_binding == StateBinding.model_validate(_BINDING)
        assert body.fixed_kwargs == {"units": "v"}

        await _call(save_version, name="p", output_schema=None, output_map=None, state_binding=None)
        body = await _active("p")
        assert (body.output_schema, body.output_map, body.state_binding) == (None, None, None)


async def test_a_field_sent_to_the_tool_form_of_the_check_is_the_one_judged() -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p")
        draft = {"output_schema": {"type": "string"}}
        verdict = await _call(validate_version, name="p", **draft)
        assert verdict["valid"] is False
        assert "object schema" in verdict["error"]
        assert await _call(validate_preset, name="q", base_tool="weather", **draft) == verdict


async def test_no_field_of_the_tool_form_but_the_name_is_required() -> None:
    for op in (save_version, validate_version):
        parameters = Tool.from_function(_make_tool(operation_metadata_of(op))).parameters
        assert parameters["required"] == ["name"]
        assert set(parameters["properties"]) == {"name", *PresetVersionSave.model_fields}


async def test_a_credential_sent_back_masked_keeps_its_stored_value() -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", base_tool="secret_sink", fixed_kwargs={"token": _SECRET, "label": "one"})
        shown = (await get_preset(name="p"))["fixed_kwargs"]
        assert shown["token"] == SECRET_PLACEHOLDER
        await save_version(name="p", fixed_kwargs={**shown, "label": "two"})
        assert (await _active("p")).fixed_kwargs == {"token": _SECRET, "label": "two"}

        await save_version(name="p", fixed_kwargs={"token": "replaced", "label": "two"})
        assert (await _active("p")).fixed_kwargs["token"] == "replaced"


async def test_a_mask_standing_for_no_stored_value_is_refused() -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", base_tool="secret_sink", fixed_kwargs={"label": "one"})
        draft = {"token": SECRET_PLACEHOLDER, "label": "one"}
        with pytest.raises(BadRequestError) as caught:
            await save_version(name="p", fixed_kwargs=draft)
        assert "/token" in caught.value.message
        assert await validate_version(name="p", fixed_kwargs=draft) == {
            "valid": False,
            "error": caught.value.message,
        }
        assert (await _active("p")).fixed_kwargs == {"label": "one"}
