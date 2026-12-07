"""The preset document's save rules: the checks whose verdict depends on the preset body alone.

Every preset write door and the versioned-document restore run :func:`check_preset_body`. It
judges the document (its description, its name, its schemas, its state binding) against the
stores a restore fills before it (templates, states), never against the live process registries
(tools, agents, extensions, the presets' per-base registries): those rules stay at the doors, and
a restored preset whose base the live registry cannot bind is quarantined by the preset rehydrate.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError
from tai42_contract.presets import PresetBody, PresetOwnership
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TemplateRef
from tai42_contract.versioning.models import DocumentRecord
from tai42_kit.utils.data.json_schema_util import InvalidJsonSchemaError, check_json_schema
from tai42_kit.utils.render import SchemaBodyError, TextBodyError, resolve_schema_body

from tai42_skeleton.model_refusals import refusals_text
from tai42_skeleton.presets.manager import branch_input_schema_error, preset_name_refusal
from tai42_skeleton.presets.maps import PresetMapError, resolve_preset_maps
from tai42_skeleton.presets.store import stored_preset_body, stored_preset_ownership
from tai42_skeleton.storage.references import assert_templates_recorded
from tai42_skeleton.template.stored_names import stored_ids_named
from tai42_skeleton.versioning.restore_checks import register_restore_check

if TYPE_CHECKING:
    from tai42_skeleton.tools.state_binding import BindingCheck

# The versioned-document kind a preset is stored under.
_PRESET_KIND = "preset"


class PresetDefinitionError(ValueError):
    """A preset body the document rules refuse; the message is the refusal a door answers with."""


def require_preset_description(description: str) -> None:
    """The preset description is the bound tool's LLM-facing docstring: it must not be blank."""
    if not description.strip():
        raise PresetDefinitionError("a preset description must not be empty")


async def output_schema_body_error(output_schema: TemplatedText | dict[str, Any] | None) -> str | None:
    """The first violation of an ``output_schema`` judged on the body alone, or ``None`` when unset or valid.

    Rejects, in order: a by-id schema whose stored resource cannot be rendered or does not render
    to a JSON object (the ``TemplatedText | dict`` union is resolved the same way the bake
    resolves it); a schema that fails the draft-2020-12 meta-schema; a non-object schema (both
    dispatch paths require an object root).
    """
    if output_schema is None:
        return None
    try:
        resolved = await resolve_schema_body("output_schema", output_schema)
    except SchemaBodyError as exc:
        return str(exc)
    if resolved is None:
        raise AssertionError
    try:
        check_json_schema(resolved)
    except InvalidJsonSchemaError as exc:
        return f"output_schema is not a valid JSON Schema: {exc}"
    if resolved.get("type") != "object":
        return 'output_schema must be an object schema ("type": "object")'
    return None


async def preset_maps_body_error(
    name: str,
    input_map: TemplatedText | str | None,
    output_map: TemplatedText | str | None,
    *,
    has_input_schema: bool,
) -> str | None:
    """The first violation of the preset ``name``'s two maps, or ``None`` when both are unset or valid.

    The rules of :func:`~tai42_skeleton.presets.maps.resolve_preset_maps`: each map renders to a
    non-empty jq program that compiles, and an input map needs an input schema.
    """
    try:
        await resolve_preset_maps(name, input_map, output_map, has_input_schema=has_input_schema)
    except (PresetMapError, TextBodyError) as exc:
        return str(exc)
    return None


async def check_preset_body(
    body: PresetBody, *, name: str, check_binding: BindingCheck, description_given: bool = True
) -> None:
    """Run the preset document's save rules over ``body`` stored under ``name``, as the writer.

    In order: the non-empty description, the name law, the output-schema body rules, the
    input-schema resolution, the map rules, whether the extensions can present the input schema,
    then the state binding when the body carries one, through ``check_binding``: the save's
    (validated, its templates attached) or the dry run's (validated only). Each body a field
    names by stored file is rendered, the writer's use of it. The document rules raise
    :class:`PresetDefinitionError`; the binding's own errors propagate as the binding validation
    raises them, for the caller to classify by type. ``description_given=False`` is the
    create-mode dry run's statement that the draft omitted ``description``: the description rule
    is then left to the create door.
    """
    await _check_body(
        body,
        name=name,
        check_binding=check_binding,
        rendered=lambda _value: True,
        description_given=description_given,
    )


async def check_restored_preset_body(body: PresetBody, *, name: str) -> None:
    """The restore's rules over ``body``: as :func:`check_preset_body`, rendering no stored file.

    A restore is no principal's use of a stored file: each one a schema or a map names must be a
    stored file the records hold, and that field's body rules run at its use; the inline fields
    are checked as the door checks them, and the binding asks the records only.
    """
    from tai42_skeleton.tools import state_binding

    refs = [
        TemplateRef(id=resource_id, site=site)
        for site, value in (
            ("output_schema", body.output_schema),
            ("input_schema", body.input_schema),
            ("input_map", body.input_map),
            ("output_map", body.output_map),
        )
        for resource_id in _stored_ids(value)
    ]
    await assert_templates_recorded(refs, PresetDefinitionError)
    await _check_body(
        body,
        name=name,
        check_binding=state_binding.validate_restored_binding,
        rendered=lambda value: not _stored_ids(value),
        description_given=True,
    )


def _stored_ids(value: Any) -> list[str]:
    return stored_ids_named(value) if isinstance(value, TemplatedText) else []


async def _check_body(
    body: PresetBody,
    *,
    name: str,
    check_binding: BindingCheck,
    rendered: Callable[[Any], bool],
    description_given: bool,
) -> None:
    """The document rules in order; a field ``rendered`` refuses is left to its use."""
    if description_given:
        require_preset_description(body.description)
    name_refusal = preset_name_refusal(name)
    if name_refusal is not None:
        raise PresetDefinitionError(name_refusal)
    await _check_field_bodies(body, name=name, rendered=rendered)
    if isinstance(body.state_binding, StateBinding):
        from tai42_skeleton.app import instance

        await check_binding(instance.app, body.state_binding)


async def _check_field_bodies(body: PresetBody, *, name: str, rendered: Callable[[Any], bool]) -> None:
    """The schema and map rules over the fields' bodies; a field ``rendered`` refuses is left to its use."""
    if rendered(body.output_schema):
        schema_error = await output_schema_body_error(body.output_schema)
        if schema_error is not None:
            raise PresetDefinitionError(schema_error)
    if rendered(body.input_schema):
        try:
            await resolve_schema_body(f"preset {name!r} input_schema", body.input_schema)
        except SchemaBodyError as exc:
            raise PresetDefinitionError(str(exc)) from exc
    maps_error = await preset_maps_body_error(
        name,
        body.input_map if rendered(body.input_map) else None,
        body.output_map if rendered(body.output_map) else None,
        has_input_schema=body.input_schema is not None,
    )
    if maps_error is not None:
        raise PresetDefinitionError(maps_error)
    if rendered(body.input_schema):
        branch_error = await branch_input_schema_error(name, body.extensions, body.input_schema)
        if branch_error is not None:
            raise PresetDefinitionError(branch_error)


async def _restore_check(record: DocumentRecord, body: dict[str, Any]) -> None:
    """The preset kind's restore check: the row's body, its ownership record, then :func:`check_restored_preset_body`.

    A body or an ownership record the model refuses raises ``ValueError`` naming each refusal,
    quoting no value.
    """
    try:
        preset = stored_preset_body(body)
    except ValidationError as exc:
        raise ValueError(refusals_text(PresetBody, exc)) from exc
    try:
        stored_preset_ownership(record)
    except ValidationError as exc:
        raise ValueError(refusals_text(PresetOwnership, exc)) from exc
    await check_restored_preset_body(preset, name=record.name)


register_restore_check(_PRESET_KIND, _restore_check)


__all__ = [
    "PresetDefinitionError",
    "check_preset_body",
    "check_restored_preset_body",
    "output_schema_body_error",
    "preset_maps_body_error",
    "require_preset_description",
]
