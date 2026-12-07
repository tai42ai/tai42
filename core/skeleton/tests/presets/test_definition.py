"""The preset document's save rules: the name law, the schema bodies, and the binding's two seams.

Each document rule raises ``PresetDefinitionError`` with the text a write door answers; the
binding's own errors propagate as the binding validation raises them.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.presets import PresetBody
from tai42_contract.states import StateBinding
from tai42_contract.states.errors import StateNotFoundError
from tai42_contract.versioning.models import DocumentRecord
from tai42_kit.utils.render import SchemaBodyError

from tai42_skeleton.presets import definition
from tai42_skeleton.presets.definition import (
    PresetDefinitionError,
    check_preset_body,
    check_restored_preset_body,
    output_schema_body_error,
    require_preset_description,
)
from tai42_skeleton.tools import state_binding as state_binding_module

from .._fakes.preset_ownership import DEPLOYMENT_PRESET_FIELDS

_BINDING = StateBinding.model_validate({"states": [{"state": "status", "subject_expr": {"content": ".x"}}]})


_RECORD = DocumentRecord(
    kind="preset",
    name="p",
    active_version=1,
    created_at="2024-01-01T00:00:00+00:00",
    ownership=DEPLOYMENT_PRESET_FIELDS,
)


def _body(**over: Any) -> PresetBody:
    return PresetBody.model_validate({"base_tool": "echo", "description": "d", **over})


def _patch_seams(monkeypatch: pytest.MonkeyPatch, error: Exception | None = None) -> dict[str, list]:
    calls: dict[str, list] = {"attach": [], "validate": [], "restore": []}

    async def _attach(app, binding) -> None:
        calls["attach"].append(binding)
        if error is not None:
            raise error

    async def _validate(app, binding) -> None:
        calls["validate"].append(binding)
        if error is not None:
            raise error

    monkeypatch.setattr(state_binding_module, "validate_and_attach_binding", _attach)

    async def _restore(app, binding) -> None:
        calls["restore"].append(binding)

    monkeypatch.setattr(state_binding_module, "validate_binding", _validate)
    monkeypatch.setattr(state_binding_module, "validate_restored_binding", _restore)
    return calls


async def test_a_name_outside_the_tool_name_alphabet_is_refused() -> None:
    with pytest.raises(PresetDefinitionError, match=r"^invalid preset name 'bad/name': must match"):
        await check_preset_body(
            _body(), name="bad/name", check_binding=state_binding_module.validate_and_attach_binding
        )


_BLANK_DESCRIPTION = "a preset description must not be empty"


@pytest.mark.parametrize("description", ["", "  "])
async def test_a_blank_description_is_refused_before_the_binding_is_checked(monkeypatch, description) -> None:
    calls = _patch_seams(monkeypatch)
    with pytest.raises(PresetDefinitionError) as caught:
        await check_preset_body(
            _body(description=description, state_binding=_BINDING.model_dump()),
            name="p",
            check_binding=state_binding_module.validate_and_attach_binding,
        )
    assert str(caught.value) == _BLANK_DESCRIPTION
    assert calls == {"attach": [], "validate": [], "restore": []}


async def test_a_draft_that_omitted_its_description_skips_the_description_rule() -> None:
    await check_preset_body(
        _body(description=""),
        name="p",
        check_binding=state_binding_module.validate_binding,
        description_given=False,
    )


async def test_the_restore_refuses_a_blank_description() -> None:
    with pytest.raises(PresetDefinitionError) as caught:
        await check_restored_preset_body(_body(description=""), name="p")
    assert str(caught.value) == _BLANK_DESCRIPTION


def test_the_description_rule_refuses_a_blank_and_passes_a_described_value() -> None:
    with pytest.raises(PresetDefinitionError) as caught:
        require_preset_description("  ")
    assert str(caught.value) == _BLANK_DESCRIPTION
    assert require_preset_description("d") is None


async def test_a_non_object_output_schema_is_refused_with_the_door_text() -> None:
    with pytest.raises(PresetDefinitionError) as caught:
        await check_preset_body(
            _body(output_schema={"type": "string"}),
            name="p",
            check_binding=state_binding_module.validate_and_attach_binding,
        )
    assert str(caught.value) == 'output_schema must be an object schema ("type": "object")'


async def test_an_output_schema_that_fails_the_meta_schema_is_refused() -> None:
    error = await output_schema_body_error({"type": 5})
    assert error is not None
    assert error.startswith("output_schema is not a valid JSON Schema: ")


def test_an_output_schema_beside_a_shape_declaring_extension_entry_is_the_clash() -> None:
    from tai42_skeleton.presets.manager import OUTPUT_SCHEMA_EXTENSION_CLASH, output_schema_extension_clash

    declares = {"shaped": True, "plain": False}

    def declares_output_schema(element: object) -> bool:
        return declares[str(element)]

    assert output_schema_extension_clash([["plain"], ["shaped"]], declares_output_schema) == (
        OUTPUT_SCHEMA_EXTENSION_CLASH
    )
    assert output_schema_extension_clash([["plain"]], declares_output_schema) is None


async def test_an_unresolvable_schema_body_is_refused_with_its_resolution_text(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _unresolvable(field: str, value: object, **kwargs: object) -> None:
        if value is not None:
            raise SchemaBodyError(f"{field}: its stored id 'gone' could not be rendered")

    monkeypatch.setattr(definition, "resolve_schema_body", _unresolvable)
    assert await output_schema_body_error({"type": "object"}) == (
        "output_schema: its stored id 'gone' could not be rendered"
    )
    with pytest.raises(PresetDefinitionError, match=r"^preset 'p' input_schema: its stored id 'gone'"):
        await check_preset_body(
            _body(input_schema={"type": "object"}),
            name="p",
            check_binding=state_binding_module.validate_and_attach_binding,
        )


async def test_a_binding_attaches_on_a_write_and_is_only_validated_on_a_dry_run(monkeypatch) -> None:
    calls = _patch_seams(monkeypatch)
    await check_preset_body(
        _body(state_binding=_BINDING.model_dump()),
        name="p",
        check_binding=state_binding_module.validate_and_attach_binding,
    )
    await check_preset_body(
        _body(state_binding=_BINDING.model_dump()), name="p", check_binding=state_binding_module.validate_binding
    )
    assert calls == {"attach": [_BINDING], "validate": [_BINDING], "restore": []}


async def test_a_binding_error_propagates_unwrapped(monkeypatch) -> None:
    error = StateNotFoundError("state 'status' is not declared")
    _patch_seams(monkeypatch, error)
    with pytest.raises(StateNotFoundError) as caught:
        await check_preset_body(
            _body(state_binding=_BINDING.model_dump()),
            name="p",
            check_binding=state_binding_module.validate_and_attach_binding,
        )
    assert caught.value is error


async def test_a_body_with_no_binding_reaches_neither_seam(monkeypatch) -> None:
    calls = _patch_seams(monkeypatch)
    await check_preset_body(_body(), name="p", check_binding=state_binding_module.validate_and_attach_binding)
    assert calls == {"attach": [], "validate": [], "restore": []}


async def test_the_restore_check_passes_the_binding_to_the_records_only_check(monkeypatch) -> None:
    calls = _patch_seams(monkeypatch)
    await definition._restore_check(_RECORD, _body(state_binding=_BINDING.model_dump()).model_dump(mode="json"))
    assert calls == {"attach": [], "validate": [], "restore": [_BINDING]}


@pytest.fixture
def gated(monkeypatch: pytest.MonkeyPatch):
    """The app's real template manager and use check, access control on, records in memory."""
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance

    from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file

    with tai42_app.bound(instance.build_app()):
        records = stage_gated_stored_files(monkeypatch)
        stage_stored_file(records, "x/schema", '{"type": "object"}', owner="x")
        stage_stored_file(records, "x/map", ".", owner="x")
        yield records


async def test_an_admin_s_restore_of_a_preset_naming_another_maker_s_private_schema_and_map_renders_neither(
    gated,
) -> None:
    from .._fakes.caller_identity import bound_caller_identity

    raw = _body(output_schema={"id": "x/schema"}, input_schema={"id": "x/schema"}, input_map={"id": "x/map"})
    with bound_caller_identity("root", is_admin=True):
        with pytest.raises(PresetDefinitionError, match="could not be fetched"):
            await check_preset_body(raw, name="p", check_binding=state_binding_module.validate_and_attach_binding)
        await definition._restore_check(_RECORD, raw.model_dump(mode="json"))
        absent = _body(output_schema={"id": "x/absent"}).model_dump(mode="json")
        with pytest.raises(PresetDefinitionError, match=r"^stored id 'x/absent' at output_schema is not a stored"):
            await definition._restore_check(_RECORD, absent)
