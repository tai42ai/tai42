"""The preset document's save rules: the name law, the schema bodies, and the binding's dry run and save.

Each document rule raises ``PresetDefinitionError`` with the text a write door answers; the
binding's own errors propagate as the binding validation raises them.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock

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
    preset_body_save,
    require_preset_description,
)
from tai42_skeleton.tools import binding_save
from tai42_skeleton.tools.binding_save import BindingSave
from tai42_skeleton.tools.programs_attach_guard import preset_holder

from .._fakes.binding_save_seam import patch_binding_save, patch_saved_binding
from .._fakes.jq_owner_views import serve_owner_views
from .._fakes.preset_ownership import DEPLOYMENT_PRESET_FIELDS

_BINDING = StateBinding.model_validate({"states": [{"state": "status", "subject_expr": {"content": ".x"}}]})


_RECORD = DocumentRecord(
    id=1,
    kind="preset",
    name="p",
    active_version=1,
    created_at="2024-01-01T00:00:00+00:00",
    ownership=DEPLOYMENT_PRESET_FIELDS,
)


def _body(**over: Any) -> PresetBody:
    return PresetBody.model_validate({"base_tool": "echo", "description": "d", **over})


def _patch_seams(monkeypatch: pytest.MonkeyPatch, error: Exception | None = None) -> dict[str, list]:
    """Patch the binding save seams to record the binding and holder each one is given."""
    calls: dict[str, list] = {
        "save": patch_saved_binding(monkeypatch, error),
        "validate": [],
        "restore": patch_binding_save(monkeypatch, binding_save).calls,
    }

    async def _validate(app, binding, *, holder, owner) -> None:
        calls["validate"].append((binding, holder))
        if error is not None:
            raise error

    monkeypatch.setattr(binding_save, "validate_binding", _validate)
    return calls


async def _save(body: PresetBody, *, name: str) -> None:
    async with preset_body_save(body, name=name):
        pass


async def _restore(document: dict[str, Any], record: DocumentRecord = _RECORD) -> None:
    async with definition._open_restore_check() as check:
        await check(record, document)


async def test_a_name_outside_the_tool_name_alphabet_is_refused() -> None:
    with pytest.raises(PresetDefinitionError, match=r"^invalid preset name 'bad/name': must match"):
        await check_preset_body(_body(), name="bad/name")


_BLANK_DESCRIPTION = "a preset description must not be empty"


@pytest.mark.parametrize("check", [_save, check_preset_body])
@pytest.mark.parametrize("description", ["", "  "])
async def test_a_blank_description_is_refused_before_the_binding_is_checked(monkeypatch, description, check) -> None:
    calls = _patch_seams(monkeypatch)
    with pytest.raises(PresetDefinitionError) as caught:
        await check(
            _body(description=description, state_binding=_BINDING.model_dump()),
            name="p",
        )
    assert str(caught.value) == _BLANK_DESCRIPTION
    assert calls == {"save": [], "validate": [], "restore": []}


async def test_a_draft_that_omitted_its_description_skips_the_description_rule() -> None:
    await check_preset_body(
        _body(description=""),
        name="p",
        description_given=False,
    )


async def test_the_restore_refuses_a_blank_description() -> None:
    with pytest.raises(PresetDefinitionError) as caught:
        await check_restored_preset_body(Mock(spec=BindingSave), _body(description=""), name="p", owner="x")
    assert str(caught.value) == _BLANK_DESCRIPTION


def test_the_description_rule_refuses_a_blank_and_passes_a_described_value() -> None:
    with pytest.raises(PresetDefinitionError) as caught:
        require_preset_description("  ")
    assert str(caught.value) == _BLANK_DESCRIPTION
    assert require_preset_description("d") is None


async def test_a_non_object_output_schema_is_refused_with_the_door_text() -> None:
    with pytest.raises(PresetDefinitionError) as caught:
        await check_preset_body(_body(output_schema={"type": "string"}), name="p")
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
        await check_preset_body(_body(input_schema={"type": "object"}), name="p")


async def test_a_binding_attaches_on_a_save_and_is_only_validated_on_a_dry_run(monkeypatch) -> None:
    calls = _patch_seams(monkeypatch)
    await _save(_body(state_binding=_BINDING.model_dump()), name="p")
    await check_preset_body(_body(state_binding=_BINDING.model_dump()), name="p")
    holder = preset_holder("p")
    assert calls == {"save": [(_BINDING, holder)], "validate": [(_BINDING, holder)], "restore": []}


async def test_a_binding_error_propagates_unwrapped(monkeypatch) -> None:
    error = StateNotFoundError("state 'status' is not declared")
    _patch_seams(monkeypatch, error)
    for check in (_save, check_preset_body):
        with pytest.raises(StateNotFoundError) as caught:
            await check(_body(state_binding=_BINDING.model_dump()), name="p")
        assert caught.value is error


async def test_a_body_with_no_binding_reaches_neither_seam(monkeypatch) -> None:
    calls = _patch_seams(monkeypatch)
    await _save(_body(), name="p")
    await check_preset_body(_body(), name="p")
    assert calls == {"save": [], "validate": [], "restore": []}


async def test_the_restore_check_passes_the_binding_to_the_records_only_check(monkeypatch) -> None:
    calls = _patch_seams(monkeypatch)
    await _restore(_body(state_binding=_BINDING.model_dump()).model_dump(mode="json"))
    assert calls == {"save": [], "validate": [], "restore": [(_BINDING, preset_holder("p"))]}


_TWO_LINES_OF_ONE_FORMAT = [
    {"from_format": "application/pdf", "to_format": "text/plain"},
    {"from_format": "application/pdf", "to_format": "text/csv"},
]


async def test_two_lines_of_one_from_format_are_refused_at_every_check(monkeypatch) -> None:
    calls = _patch_seams(monkeypatch)
    body = _body(conversions=_TWO_LINES_OF_ONE_FORMAT, state_binding=_BINDING.model_dump())
    for refused in (
        _save(body, name="p"),
        check_preset_body(body, name="p"),
        _restore(body.model_dump(mode="json")),
    ):
        with pytest.raises(PresetDefinitionError) as caught:
            await refused
        assert str(caught.value) == "application/pdf is converted by two lines: a place has one line per from-format"
    assert calls == {"save": [], "validate": [], "restore": []}


async def test_a_restored_map_composes_in_the_archived_owner_s_view(monkeypatch) -> None:
    _patch_seams(monkeypatch)
    asked = serve_owner_views(alice="def mine: .;")
    document = _body(output_map="mine").model_dump(mode="json")
    owned = {"owner": "alice"}
    await _restore(document, _RECORD.model_copy(update={"ownership": DEPLOYMENT_PRESET_FIELDS | owned}))
    assert asked == ["alice"]
    with pytest.raises(PresetDefinitionError, match=r"^output_map is refused: .*mine/0 is not defined"):
        await _restore(document)


@pytest.fixture
def gated(monkeypatch: pytest.MonkeyPatch):
    """The app's real template manager and use check, access control on, records in memory."""
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app.build import build_app

    from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file

    with tai42_app.bound(build_app()):
        records = stage_gated_stored_files(monkeypatch)
        stage_stored_file(records, "x/schema", '{"type": "object"}', owner="x")
        stage_stored_file(records, "x/map", ".", owner="x")
        yield records


async def test_an_admin_s_restore_of_a_preset_naming_another_maker_s_private_schema_and_map_renders_neither(
    gated, monkeypatch
) -> None:
    from .._fakes.caller_identity import bound_caller_identity

    _patch_seams(monkeypatch)
    raw = _body(output_schema={"id": "x/schema"}, input_schema={"id": "x/schema"}, input_map={"id": "x/map"})
    with bound_caller_identity("root", is_admin=True):
        with pytest.raises(PresetDefinitionError, match="could not be fetched"):
            await check_preset_body(raw, name="p")
        await _restore(raw.model_dump(mode="json"))
        absent = _body(output_schema={"id": "x/absent"}).model_dump(mode="json")
        with pytest.raises(PresetDefinitionError, match=r"^stored id 'x/absent' at output_schema is not a stored"):
            await _restore(absent)


@pytest.mark.parametrize(
    "sharing", [{}, {"visibility": "shared", "shared_with": ["root"]}], ids=["private", "shared-with-the-restorer"]
)
async def test_an_admin_s_restore_of_a_preset_whose_inline_map_computes_its_include_name_renders_nothing(
    gated, monkeypatch, sharing
) -> None:
    from tai42_skeleton.app import instance

    from .._fakes.caller_identity import bound_caller_identity
    from .._fakes.gated_stored_files import stage_stored_file
    from .._fakes.memory_storage import InMemoryBytesStorage

    _patch_seams(monkeypatch)
    stage_stored_file(gated, "x/part", ".", owner="x", **sharing)
    raw = _body(input_schema={"type": "object"}, input_map={"content": '{% include "x/pa" ~ "rt" %}'})
    provider = instance.app.storage.provider
    assert isinstance(provider, InMemoryBytesStorage)
    reads_before = len(provider.calls)

    with bound_caller_identity("root", is_admin=True):
        await _restore(raw.model_dump(mode="json"))

    assert [call for call in provider.calls[reads_before:] if call[0] != "stat"] == []


@pytest.mark.parametrize(
    ("schema", "refusal"),
    [
        ({"type": "strng"}, "input_schema is not a valid JSON Schema: "),
        ({"type": "object", "properties": {"n": {"type": "strng"}}}, "input_schema is not a valid JSON Schema: "),
        ({"type": "array"}, 'input_schema must be an object schema ("type": "object")'),
        ({"properties": {}}, 'input_schema must be an object schema ("type": "object")'),
    ],
)
async def test_an_input_schema_no_call_could_be_checked_against_is_refused(
    schema: dict[str, Any], refusal: str
) -> None:
    with pytest.raises(PresetDefinitionError) as caught:
        await check_preset_body(_body(input_schema=schema), name="p")
    assert str(caught.value).startswith(refusal)


async def test_a_restore_admits_a_displaced_key_and_no_door_does(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_seams(monkeypatch)
    document = _body().model_dump(mode="json")
    await _restore(document, _RECORD.model_copy(update={"name": "relay~1"}))
    for name in ("relay~0", "~1", "re/lay~1"):
        with pytest.raises(PresetDefinitionError, match=r"^invalid preset name"):
            await _restore(document, _RECORD.model_copy(update={"name": name}))
    with pytest.raises(PresetDefinitionError, match=r"^invalid preset name 'relay~1'"):
        await check_preset_body(_body(), name="relay~1")
