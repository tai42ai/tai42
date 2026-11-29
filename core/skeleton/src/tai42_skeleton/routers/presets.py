"""HTTP routes for the presets surface — ``/api/presets*`` (all AUTHED).

A preset's ``fixed_kwargs`` can carry credentials, so every door here is treated
like the tool surface: authed. The routes are thin adapters over the operations in
:mod:`tai42_skeleton.operations.presets` — no preset logic lives here. Each mutating
door's body is parsed and validated at the HTTP edge into the operation's flat
arguments (producing an explicit 400 surface); the operation owns the
register/reload engine, the versioned store, the ``list_changed`` emit, and the
worker-bus fan-out.

The doors:

* ``GET /api/presets`` — one row per STORE-BACKED record (the presets plus the
  ``conflicted`` quarantined ones).
* ``POST /api/presets`` — create, ATOMIC (ordered name pre-checks → base rule →
  agent-authoring → combo/schema/bind validation → store write THEN register →
  ``list_changed`` → bus rebind).
* ``GET /api/presets/{name}`` — the store record + the active ``fixed_kwargs``.
* ``GET /api/presets/{name}/versions`` / ``.../versions/{version}`` — the version
  history / one version.
* ``POST /api/presets/{name}/versions`` — save a new version (carry-forward
  sentinels) then reload; ``list_changed`` GUARDED on a real wire/extension change.
* ``POST /api/presets/{name}/rollback`` — re-point the active version then reload.
* ``POST /api/presets/{name}/rename`` — rename, ATOMIC (a preset's name IS its live
  tool name; new bound BEFORE the old is torn down).
* ``DELETE /api/presets/{name}`` — soft-delete a live record (or HARD-delete a
  conflicted one) then tear down + fan out.
* ``GET /api/presets/{name}/referees?action=rename|delete`` — the live holders the rename
  or delete gate would refuse on (the gate's own gather).
* ``POST /api/presets/validate`` — dry-run a create/version draft (200 verdict).
* ``PUT /api/presets/{name}/versions/{version}/tags`` — relabel a version.
* ``POST /api/presets/{name}/share`` / ``.../unshare`` — the owner shares the preset (every
  version) with named principals or ``*``, or returns it to private.

Every list row and read carries the preset's ownership fields; the list answers the caller's
reach, a read of one preset is a read act and every write the owner's.

Success bodies are ``{"data": ...}``; failures are ``{"error": "<message>"}``.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations import BadRequestError, operation_metadata_of, register_operation_route
from tai42_skeleton.operations.adapter import read_json_object, refuse_unknown_fields
from tai42_skeleton.operations.presets import (
    PresetCreate,
    PresetVersionSave,
    read_create_extensions,
    read_edit_extensions,
    read_input_map,
    read_input_schema,
    read_output_map,
    read_output_schema,
    read_state_binding,
)
from tai42_skeleton.operations.presets import (
    create_preset as _create_preset_op,
)
from tai42_skeleton.operations.presets import (
    delete_preset as _delete_preset_op,
)
from tai42_skeleton.operations.presets import (
    get_preset as _get_preset_op,
)
from tai42_skeleton.operations.presets import (
    get_version as _get_version_op,
)
from tai42_skeleton.operations.presets import (
    list_presets as _list_presets_op,
)
from tai42_skeleton.operations.presets import (
    list_versions as _list_versions_op,
)
from tai42_skeleton.operations.presets import (
    preset_referees as _preset_referees_op,
)
from tai42_skeleton.operations.presets import (
    rename_preset as _rename_preset_op,
)
from tai42_skeleton.operations.presets import (
    rollback_preset as _rollback_preset_op,
)
from tai42_skeleton.operations.presets import (
    save_version as _save_version_op,
)
from tai42_skeleton.operations.presets import (
    set_preset_version_tags as _set_preset_version_tags_op,
)
from tai42_skeleton.operations.presets import (
    share_preset as _share_preset_op,
)
from tai42_skeleton.operations.presets import (
    unshare_preset as _unshare_preset_op,
)
from tai42_skeleton.operations.presets import (
    validate_preset as _validate_preset_op,
)

#: The presets family's door.
API_PRESETS_DOOR = DoorDeclaration(
    name="api:presets",
    identity="caller",
    thread="one-shot",
    may_start=("tool-run",),
    studio_page="presets",
    owner=__name__,
)
register_door(API_PRESETS_DOOR)

# -- request-body readers (HTTP-edge parsing; raise the byte-stable 400) ------


def _require_str(body: dict[str, Any], field: str) -> str:
    value = body.get(field)
    if not isinstance(value, str) or not value:
        raise BadRequestError(f"body must contain a non-empty string {field!r}")
    return value


def _optional_str(body: dict[str, Any], field: str, default: str = "") -> str:
    value = body.get(field, default)
    if not isinstance(value, str):
        raise BadRequestError(f"{field!r} must be a string")
    return value


def _optional_dict(body: dict[str, Any], field: str) -> dict[str, Any]:
    value = body.get(field, {})
    if not isinstance(value, dict):
        raise BadRequestError(f"{field!r} must be a JSON object")
    return value


# -- HTTP-edge extractors (validate the body; produce the op's flat kwargs) ----


async def _extract_create(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    refuse_unknown_fields(body, PresetCreate.model_fields, "preset create")
    return {
        "name": _require_str(body, "name"),
        "base_tool": _require_str(body, "base_tool"),
        "description": _require_str(body, "description"),
        "fixed_kwargs": _optional_dict(body, "fixed_kwargs"),
        "extensions": read_create_extensions("extensions" in body, body.get("extensions")),
        "output_schema": read_output_schema(body.get("output_schema")),
        "input_schema": read_input_schema(body.get("input_schema")),
        "input_map": read_input_map(body.get("input_map")),
        "output_map": read_output_map(body.get("output_map")),
        "state_binding": read_state_binding(body.get("state_binding")),
    }


async def _extract_save_version(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    refuse_unknown_fields(body, PresetVersionSave.model_fields, "preset version")
    fields = (
        "fixed_kwargs",
        "extensions",
        "output_schema",
        "input_schema",
        "input_map",
        "output_map",
        "description",
        "state_binding",
    )
    if not any(field in body for field in fields):
        raise BadRequestError(f"body must provide at least one of {', '.join(repr(field) for field in fields)}")
    fixed_kwargs = body.get("fixed_kwargs")
    if fixed_kwargs is not None and not isinstance(fixed_kwargs, dict):
        raise BadRequestError("'fixed_kwargs' must be a JSON object")
    extensions = read_edit_extensions("extensions" in body, body.get("extensions"))
    # ``output_schema`` carry-forward is distinct: PRESENT (even as ``null``) is a
    # deliberate value (a ``null`` CLEARS the field); ABSENT carries the active value
    # forward. ``None`` alone cannot signal both, so a presence flag drives the
    # store's carry-forward sentinel in the operation.
    output_schema_provided = "output_schema" in body
    output_schema = read_output_schema(body.get("output_schema")) if output_schema_provided else None
    # ``input_schema`` carry-forward mirrors ``output_schema`` exactly: PRESENT (even as
    # ``null``) is a deliberate value (a ``null`` CLEARS the field); ABSENT carries the
    # active value forward. ``None`` alone cannot signal both, so a presence flag drives
    # the store's carry-forward sentinel in the operation.
    input_schema_provided = "input_schema" in body
    input_schema = read_input_schema(body.get("input_schema")) if input_schema_provided else None
    # The two maps follow the same presence-flag carry-forward.
    input_map_provided = "input_map" in body
    input_map = read_input_map(body.get("input_map")) if input_map_provided else None
    output_map_provided = "output_map" in body
    output_map = read_output_map(body.get("output_map")) if output_map_provided else None
    # ``description`` follows the None-carry sentinel: absent → carry forward (``None``);
    # present → set it (the resulting value is validated non-empty in the store view, so
    # an explicit ``""`` is rejected there). It must be a string when present.
    description = None
    if "description" in body:
        description = body["description"]
        if not isinstance(description, str):
            raise BadRequestError("'description' must be a string")
    # ``state_binding`` mirrors ``input_schema``'s presence flag: PRESENT (even ``null``) is
    # a deliberate value (``null`` CLEARS the binding), ABSENT carries the active value
    # forward — the presence flag drives the store's carry-forward sentinel in the operation.
    state_binding_provided = "state_binding" in body
    state_binding = read_state_binding(body.get("state_binding")) if state_binding_provided else None
    return {
        "fixed_kwargs": fixed_kwargs,
        "extensions": extensions,
        "output_schema": output_schema,
        "output_schema_provided": output_schema_provided,
        "input_schema": input_schema,
        "input_schema_provided": input_schema_provided,
        "input_map": input_map,
        "input_map_provided": input_map_provided,
        "output_map": output_map,
        "output_map_provided": output_map_provided,
        "description": description,
        "state_binding": state_binding,
        "state_binding_provided": state_binding_provided,
    }


async def _extract_rollback(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    version = body.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise BadRequestError("body must contain an integer 'version'")
    return {"version": version}


async def _extract_rename(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    return {"new_name": _require_str(body, "new_name")}


async def _extract_validate(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    name = _require_str(body, "name")
    base_tool_present = "base_tool" in body and body.get("base_tool") is not None
    description_present = "description" in body and body.get("description") is not None
    fixed_kwargs_present = "fixed_kwargs" in body and body.get("fixed_kwargs") is not None
    return {
        "name": name,
        "base_tool": _require_str(body, "base_tool") if base_tool_present else None,
        "description": _optional_str(body, "description") if description_present else None,
        "fixed_kwargs": _optional_dict(body, "fixed_kwargs") if fixed_kwargs_present else None,
        "extensions_present": "extensions" in body,
        "extensions_value": body.get("extensions"),
        "output_schema_present": "output_schema" in body,
        "output_schema_value": body.get("output_schema"),
        "input_schema_present": "input_schema" in body,
        "input_schema_value": body.get("input_schema"),
        "input_map_present": "input_map" in body,
        "input_map_value": body.get("input_map"),
        "output_map_present": "output_map" in body,
        "output_map_value": body.get("output_map"),
        "state_binding_present": "state_binding" in body,
        "state_binding_value": body.get("state_binding"),
    }


async def _extract_version_tags(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    tags = body.get("tags")
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise BadRequestError("body must contain a 'tags' list of strings")
    return {"tags": tags}


# -- route registrations (thin adapters over the operations) -----------------


list_presets = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_presets_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets",
    method="GET",
    action="read",
)

create_preset = register_operation_route(
    tai42_app,
    operation_metadata_of(_create_preset_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets",
    method="POST",
    context_extractor=_extract_create,
    action="write",
)

get_preset = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_preset_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets/{name}",
    method="GET",
    action="read",
)

list_versions = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_versions_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets/{name}/versions",
    method="GET",
    action="read",
)

get_version = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_version_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets/{name}/versions/{version}",
    method="GET",
    action="read",
)

save_version = register_operation_route(
    tai42_app,
    operation_metadata_of(_save_version_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets/{name}/versions",
    method="POST",
    context_extractor=_extract_save_version,
    action="write",
)

rollback_preset = register_operation_route(
    tai42_app,
    operation_metadata_of(_rollback_preset_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets/{name}/rollback",
    method="POST",
    context_extractor=_extract_rollback,
    action="write",
)

rename_preset = register_operation_route(
    tai42_app,
    operation_metadata_of(_rename_preset_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets/{name}/rename",
    method="POST",
    context_extractor=_extract_rename,
    action="write",
)

delete_preset = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_preset_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets/{name}",
    method="DELETE",
    action="write",
)

preset_referees = register_operation_route(
    tai42_app,
    operation_metadata_of(_preset_referees_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets/{name}/referees",
    method="GET",
    action="read",
)

validate_preset = register_operation_route(
    tai42_app,
    operation_metadata_of(_validate_preset_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets/validate",
    method="POST",
    context_extractor=_extract_validate,
    action="write",
)

set_preset_version_tags = register_operation_route(
    tai42_app,
    operation_metadata_of(_set_preset_version_tags_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets/{name}/versions/{version}/tags",
    method="PUT",
    context_extractor=_extract_version_tags,
    action="write",
)

share_preset = register_operation_route(
    tai42_app,
    operation_metadata_of(_share_preset_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets/{name}/share",
    method="POST",
    action="write",
)

unshare_preset = register_operation_route(
    tai42_app,
    operation_metadata_of(_unshare_preset_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets/{name}/unshare",
    method="POST",
    action="write",
)
