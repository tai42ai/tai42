"""The preset document's save rules: the checks whose verdict depends on the preset body alone.

The preset validate door runs :func:`check_preset_body`, writing nothing; every preset write door
holds :func:`preset_body_save` around its write; the versioned-document restore admits every
document into one binding save region over the whole import. The rules judge the document (its
description, its name, its schemas, its state binding) against the stores a restore fills before
it (templates, states), never against the live process registries (tools, agents, extensions, the
presets' per-base registries): those rules stay at the doors, and a restored preset whose base the
live registry cannot bind is quarantined by the preset rehydrate.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError
from tai42_contract.presets import PresetBody, PresetOwnership
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TemplateRef
from tai42_contract.versioning.models import DocumentRecord
from tai42_kit.model_refusals import refusals_text
from tai42_kit.template.stored_names import reads_stored_text, stored_ids_named
from tai42_kit.utils.data.json_schema_util import InvalidJsonSchemaError, check_json_schema
from tai42_kit.utils.render import SchemaBodyError, TextBodyError, resolve_schema_body

from tai42_skeleton.media_formats.lines import ConversionLinesRefusedError, check_lines
from tai42_skeleton.presets.manager import branch_input_schema_error, preset_name_refusal
from tai42_skeleton.presets.maps import PresetMapError, resolve_preset_maps
from tai42_skeleton.presets.owner_view import texts_owner
from tai42_skeleton.presets.quarantine import displaced_key_name
from tai42_skeleton.presets.store import stored_preset_body, stored_preset_ownership
from tai42_skeleton.storage.references import assert_templates_recorded
from tai42_skeleton.template.stored_uses import TextHolder, held_by
from tai42_skeleton.versioning.restore_checks import (
    BodyReader,
    RestoreChecker,
    register_body_reader,
    register_restore_check,
)

if TYPE_CHECKING:
    from tai42_skeleton.tools.binding_save import BindingSave

# The versioned-document kind a preset is stored under.
_PRESET_KIND = "preset"


class PresetDefinitionError(ValueError):
    """A preset body the document rules refuse; the message is the refusal a door answers with."""


_MAPS = ("input_map", "output_map")


def _field_refs(body: PresetBody, fields: tuple[str, ...], *, required_only: bool = False) -> list[TemplateRef]:
    return [
        TemplateRef(id=resource_id, site=field)
        for field in fields
        if isinstance(value := getattr(body, field), TemplatedText)
        for resource_id in stored_ids_named(value, required_only=required_only)
    ]


def preset_schema_refs(body: PresetBody) -> list[TemplateRef]:
    """The stored ids ``body``'s schemas name, each at its own field."""
    return _field_refs(body, ("output_schema", "input_schema"))


def preset_template_refs(body: PresetBody) -> list[TemplateRef]:
    """The stored ids ``body``'s schemas and maps name, each at its own field."""
    return [*preset_schema_refs(body), *_field_refs(body, _MAPS)]


def preset_held_refs(body: PresetBody) -> list[TemplateRef]:
    """The stored ids ``body``'s schemas and maps keep from a delete, each at its own field.

    A map goes on without a file it names only under ``ignore missing``, so it keeps none of those.
    """
    return [*preset_schema_refs(body), *_field_refs(body, _MAPS, required_only=True)]


def require_preset_description(description: str) -> None:
    """The preset description is the bound tool's LLM-facing docstring: it must not be blank."""
    if not description.strip():
        raise PresetDefinitionError("a preset description must not be empty")


async def output_schema_body_error(output_schema: TemplatedText | dict[str, Any] | None) -> str | None:
    """The first violation of an ``output_schema`` judged on the body alone, or ``None`` when unset or valid.

    Rejects, in order: a by-id schema whose stored resource cannot be rendered or does not render
    to a JSON object (the ``TemplatedText | dict`` union is resolved the same way the bake
    resolves it); a schema that fails the draft-2020-12 meta-schema; a non-object schema (it
    describes an MCP result's structured content, which is an object).
    """
    return await _object_schema_error("output_schema", output_schema, rendered_as="output_schema")


async def input_schema_body_error(name: str, input_schema: TemplatedText | dict[str, Any] | None) -> str | None:
    """The first violation of the preset ``name``'s ``input_schema``, or ``None`` when unset or valid.

    The rules of :func:`output_schema_body_error`, for the object a caller sends: the schema renders
    to a JSON object, passes the draft-2020-12 meta-schema and has an object root.
    """
    return await _object_schema_error("input_schema", input_schema, rendered_as=f"preset {name!r} input_schema")


async def _object_schema_error(
    field: str, schema: TemplatedText | dict[str, Any] | None, *, rendered_as: str
) -> str | None:
    if schema is None:
        return None
    try:
        resolved = await resolve_schema_body(rendered_as, schema)
    except SchemaBodyError as exc:
        return str(exc)
    if resolved is None:
        raise AssertionError
    try:
        check_json_schema(resolved)
    except InvalidJsonSchemaError as exc:
        return f"{field} is not a valid JSON Schema: {exc}"
    if resolved.get("type") != "object":
        return f'{field} must be an object schema ("type": "object")'
    return None


async def preset_maps_body_error(
    name: str,
    input_map: TemplatedText | str | None,
    output_map: TemplatedText | str | None,
    *,
    has_input_schema: bool,
    owner: TextHolder | None = None,
) -> str | None:
    """The first violation of the preset ``name``'s two maps, or ``None`` when both are unset or valid.

    The rules of :func:`~tai42_skeleton.presets.maps.resolve_preset_maps`: each map renders to a
    non-empty jq program that compiles, and an input map needs an input schema. The maps are the
    principal's ``owner`` answers; with none, the preset's (:func:`~tai42_skeleton.presets.owner_view.texts_owner`).
    """
    try:
        await resolve_preset_maps(
            name, input_map, output_map, has_input_schema=has_input_schema, owner=owner or texts_owner(name)
        )
    except (PresetMapError, TextBodyError) as exc:
        return str(exc)
    return None


async def check_preset_body(body: PresetBody, *, name: str, description_given: bool = True) -> None:
    """Run the preset document's save rules over ``body`` stored under ``name``, as the writer, writing nothing.

    In order: the non-empty description, the name law, the form of the conversion lines, the
    output-schema body rules, the input-schema body rules, the map rules, whether the extensions can
    present the input schema, then the state binding when the body carries one, validated as its save
    would admit it. Each body a field names by stored file is rendered, the writer's use of it. The
    document rules raise :class:`PresetDefinitionError`; the binding's own errors propagate as the
    binding validation raises them, for the caller to classify by type. ``description_given=False`` is the
    create-mode dry run's statement that the draft omitted ``description``: the description rule
    is then left to the create door.
    """
    await _check_document(body, name=name, rendered=lambda _value: True, description_given=description_given)
    if isinstance(body.state_binding, StateBinding):
        from tai42_skeleton.app import instance
        from tai42_skeleton.tools import binding_save
        from tai42_skeleton.tools.programs_attach_guard import preset_holder

        await binding_save.validate_binding(
            instance.app, body.state_binding, holder=preset_holder(name), owner=await texts_owner(name)()
        )


@asynccontextmanager
async def preset_body_save(body: PresetBody, *, name: str) -> AsyncIterator[None]:
    """Run the document rules over ``body``, then hold its binding's save region for the door's write.

    The region admits the binding — validated, its templates attached — and keeps the attachments
    only if the body completes; a body with no binding opens no region. Errors raise as
    :func:`check_preset_body` raises them.
    """
    await _check_document(body, name=name, rendered=lambda _value: True, description_given=True)
    if not isinstance(body.state_binding, StateBinding):
        yield
        return
    from tai42_skeleton.app import instance
    from tai42_skeleton.tools import binding_save
    from tai42_skeleton.tools.programs_attach_guard import preset_holder

    async with binding_save.saved_binding(
        instance.app, body.state_binding, holder=preset_holder(name), owner=await texts_owner(name)()
    ):
        yield


async def check_restored_preset_body(save: BindingSave, body: PresetBody, *, name: str, owner: str) -> None:
    """The restore's rules over ``body``: as :func:`check_preset_body`, rendering no stored file.

    A restore is no principal's use of a stored file: each one a schema or a map names must be a
    stored file the records hold, and a field that loads one, by id or by a literal or computed
    name, has its body rules run at its use; the other fields are checked as the door checks them, the
    maps and the binding in the view of ``owner``, the archived record's.
    The binding is admitted into the import's region ``save`` as a restore's, which asks the
    records only. A displaced record's key is a name here as any other.
    """
    await assert_templates_recorded(preset_template_refs(body), PresetDefinitionError)
    await _check_document(
        body,
        name=name,
        rendered=lambda value: not _loads_stored_text(value),
        description_given=True,
        restored_owner=owner,
    )
    if isinstance(body.state_binding, StateBinding):
        from tai42_skeleton.tools.programs_attach_guard import preset_holder

        await save.admit_restored(body.state_binding, holder=preset_holder(name), owner=owner)


def _loads_stored_text(value: Any) -> bool:
    return isinstance(value, TemplatedText) and reads_stored_text(value)


async def _check_document(
    body: PresetBody,
    *,
    name: str,
    rendered: Callable[[Any], bool],
    description_given: bool,
    restored_owner: str | None = None,
) -> None:
    """The document rules in order; a field ``rendered`` refuses is left to its use.

    ``restored_owner`` is the archived owner of a restored record, whose maps are its own. A displaced key is
    then admitted as a name: a stored record may stand under one, no door writes one.
    """
    if description_given:
        require_preset_description(body.description)
    name_refusal = (
        None if restored_owner is not None and displaced_key_name(name) is not None else preset_name_refusal(name)
    )
    if name_refusal is not None:
        raise PresetDefinitionError(name_refusal)
    await _check_field_bodies(body, name=name, rendered=rendered, restored_owner=restored_owner)


async def _check_field_bodies(
    body: PresetBody, *, name: str, rendered: Callable[[Any], bool], restored_owner: str | None
) -> None:
    """The line, schema and map rules over the fields' bodies; a field ``rendered`` refuses is left to its use."""
    try:
        check_lines(body.conversions)
    except ConversionLinesRefusedError as exc:
        raise PresetDefinitionError(str(exc)) from exc
    if rendered(body.output_schema):
        schema_error = await output_schema_body_error(body.output_schema)
        if schema_error is not None:
            raise PresetDefinitionError(schema_error)
    if rendered(body.input_schema):
        schema_error = await input_schema_body_error(name, body.input_schema)
        if schema_error is not None:
            raise PresetDefinitionError(schema_error)
    maps_error = await preset_maps_body_error(
        name,
        body.input_map if rendered(body.input_map) else None,
        body.output_map if rendered(body.output_map) else None,
        has_input_schema=body.input_schema is not None,
        owner=None if restored_owner is None else held_by(restored_owner),
    )
    if maps_error is not None:
        raise PresetDefinitionError(maps_error)
    if rendered(body.input_schema):
        branch_error = await branch_input_schema_error(name, body.extensions, body.input_schema)
        if branch_error is not None:
            raise PresetDefinitionError(branch_error)


async def _check_restored(save: BindingSave, record: DocumentRecord, body: dict[str, Any]) -> None:
    """One preset document's restore check: its ownership record, then :func:`check_restored_preset_body`.

    An ownership record the model refuses raises ``ValueError`` naming each refusal, quoting no
    value. The restore has read ``body`` before it asks.
    """
    preset = stored_preset_body(body)
    try:
        ownership = stored_preset_ownership(record)
    except ValidationError as exc:
        raise ValueError(refusals_text(PresetOwnership, exc)) from exc
    await check_restored_preset_body(save, preset, name=record.name, owner=ownership.owner)


@asynccontextmanager
async def _open_restore_check() -> AsyncIterator[RestoreChecker]:
    """The preset kind's restore checker: one binding save region over the whole import."""
    from tai42_skeleton.app import instance
    from tai42_skeleton.tools import binding_save

    async with binding_save.binding_save(instance.app) as save:

        async def check(record: DocumentRecord, body: dict[str, Any]) -> None:
            await _check_restored(save, record, body)

        yield check


register_body_reader(_PRESET_KIND, BodyReader(PresetBody, stored_preset_body))
register_restore_check(_PRESET_KIND, _open_restore_check)


__all__ = [
    "PresetDefinitionError",
    "check_preset_body",
    "check_restored_preset_body",
    "input_schema_body_error",
    "output_schema_body_error",
    "preset_body_save",
    "preset_maps_body_error",
    "require_preset_description",
]
