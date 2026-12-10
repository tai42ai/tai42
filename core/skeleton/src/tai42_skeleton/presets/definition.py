"""The preset document's save rules: the checks whose verdict depends on the preset body alone.

The preset validate door runs :func:`check_preset_body`, writing nothing; every preset write door
holds :func:`preset_body_save` around its write; the versioned-document restore admits every
document into one binding save region over the whole import. The rules judge the document (its
name, its schemas, its state binding) against the stores a restore fills before it (templates,
states), never against the live process registries (tools, agents, extensions, the presets'
per-base registries): those rules stay at the doors, and a restored preset whose base the live
registry cannot bind is quarantined by the preset rehydrate.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from tai42_contract.agent import PRESET_NAME_PATTERN
from tai42_contract.presets import PresetBody
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import TemplatedText
from tai42_kit.utils.data.json_schema_util import InvalidJsonSchemaError, check_json_schema
from tai42_kit.utils.render import SchemaBodyError, TextBodyError, resolve_schema_body

from tai42_skeleton.presets.manager import branch_input_schema_error, is_valid_preset_name
from tai42_skeleton.presets.maps import PresetMapError, resolve_preset_maps
from tai42_skeleton.presets.store import stored_preset_body
from tai42_skeleton.versioning.restore_checks import RestoreChecker, register_restore_check

# The versioned-document kind a preset is stored under.
_PRESET_KIND = "preset"


class PresetDefinitionError(ValueError):
    """A preset body the document rules refuse; the message is the refusal a door answers with."""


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


async def _check_document(body: PresetBody, *, name: str) -> None:
    """Run the document rules over ``body`` stored under ``name``; a refusal raises :class:`PresetDefinitionError`.

    In order: the name law, the output-schema body rules, the input-schema resolution, the map rules, then
    whether the extensions can present the input schema.
    """
    if not is_valid_preset_name(name):
        raise PresetDefinitionError(f"invalid preset name {name!r}: must match {PRESET_NAME_PATTERN}")
    schema_error = await output_schema_body_error(body.output_schema)
    if schema_error is not None:
        raise PresetDefinitionError(schema_error)
    try:
        await resolve_schema_body(f"preset {name!r} input_schema", body.input_schema)
    except SchemaBodyError as exc:
        raise PresetDefinitionError(str(exc)) from exc
    maps_error = await preset_maps_body_error(
        name, body.input_map, body.output_map, has_input_schema=body.input_schema is not None
    )
    if maps_error is not None:
        raise PresetDefinitionError(maps_error)
    branch_error = await branch_input_schema_error(name, body.extensions, body.input_schema)
    if branch_error is not None:
        raise PresetDefinitionError(branch_error)


async def check_preset_body(body: PresetBody, *, name: str) -> None:
    """Run the preset document's save rules over ``body`` stored under ``name``, writing nothing.

    The document rules (raising :class:`PresetDefinitionError`), then the state binding when the
    body carries one, validated as its save would admit it; the binding's own errors propagate as
    the binding validation raises them, for the caller to classify by type.
    """
    await _check_document(body, name=name)
    if isinstance(body.state_binding, StateBinding):
        from tai42_skeleton.app import instance
        from tai42_skeleton.tools import binding_save
        from tai42_skeleton.tools.programs_attach_guard import preset_holder

        await binding_save.validate_binding(instance.app, body.state_binding, holder=preset_holder(name))


@asynccontextmanager
async def preset_body_save(body: PresetBody, *, name: str) -> AsyncIterator[None]:
    """Run the document rules over ``body``, then hold its binding's save region for the door's write.

    The region admits the binding — validated, its templates attached — and keeps the attachments
    only if the body completes; a body with no binding opens no region. Errors raise as
    :func:`check_preset_body` raises them.
    """
    await _check_document(body, name=name)
    if not isinstance(body.state_binding, StateBinding):
        yield
        return
    from tai42_skeleton.app import instance
    from tai42_skeleton.tools import binding_save
    from tai42_skeleton.tools.programs_attach_guard import preset_holder

    async with binding_save.saved_binding(instance.app, body.state_binding, holder=preset_holder(name)):
        yield


@asynccontextmanager
async def _open_restore_check() -> AsyncIterator[RestoreChecker]:
    """The preset kind's restore checker: one binding save region over the whole import.

    Each document's active body runs the document rules, and its binding is admitted into the
    region, which keeps the attachments only if the import commits.
    """
    from tai42_skeleton.app import instance
    from tai42_skeleton.tools import binding_save
    from tai42_skeleton.tools.programs_attach_guard import preset_holder

    async with binding_save.binding_save(instance.app) as save:

        async def check(name: str, body: dict[str, Any]) -> None:
            preset = stored_preset_body(name, body)
            await _check_document(preset, name=name)
            if isinstance(preset.state_binding, StateBinding):
                await save.admit(preset.state_binding, holder=preset_holder(name))

        yield check


register_restore_check(_PRESET_KIND, _open_restore_check)


__all__ = [
    "PresetDefinitionError",
    "check_preset_body",
    "output_schema_body_error",
    "preset_body_save",
    "preset_maps_body_error",
]
