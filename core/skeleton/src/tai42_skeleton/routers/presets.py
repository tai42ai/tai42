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
  sentinels) then reload → ``list_changed`` → bus rebind.
* ``POST /api/presets/{name}/rollback`` — re-point the active version then reload →
  ``list_changed`` → bus rebind.
* ``POST /api/presets/{name}/rename`` — rename, ATOMIC (a preset's name IS its live
  tool name; new bound BEFORE the old is torn down).
* ``DELETE /api/presets/{name}`` — soft-delete a live record (or HARD-delete a
  conflicted one) then tear down + fan out.
* ``GET /api/presets/{name}/referees?action=rename|delete`` — the live holders the rename
  or delete gate would refuse on (the gate's own gather).
* ``POST /api/presets/validate`` / ``POST /api/presets/{name}/versions/validate`` — dry-run a
  create's / a new version's draft (200 verdict).
* ``PUT /api/presets/{name}/versions/{version}/tags`` — relabel a version.
* ``POST /api/presets/{name}/share`` / ``.../unshare`` — the owner shares the preset (every
  version) with named principals or ``*``, or returns it to private.

Every list row and read carries the preset's ownership fields; the list answers the caller's
reach, a read of one preset is a read act and every write the owner's.

Success bodies are ``{"data": ...}``; failures are ``{"error": "<message>"}``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import (
    read_json_object,
    refuse_unknown_fields,
    register_operation_route,
    require_body_int,
)
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.presets.create import create_preset as _create_preset_op
from tai42_skeleton.operations.presets.delete import delete_preset as _delete_preset_op
from tai42_skeleton.operations.presets.models import PresetCreate, PresetValidate, PresetVersionSave
from tai42_skeleton.operations.presets.ownership import share_preset as _share_preset_op
from tai42_skeleton.operations.presets.ownership import unshare_preset as _unshare_preset_op
from tai42_skeleton.operations.presets.read import get_preset as _get_preset_op
from tai42_skeleton.operations.presets.read import get_version as _get_version_op
from tai42_skeleton.operations.presets.read import list_presets as _list_presets_op
from tai42_skeleton.operations.presets.read import list_versions as _list_versions_op
from tai42_skeleton.operations.presets.read import preset_referees as _preset_referees_op
from tai42_skeleton.operations.presets.readers import (
    read_edit_extensions,
    read_input_map,
    read_input_schema,
    read_output_map,
    read_output_schema,
    read_state_binding,
)
from tai42_skeleton.operations.presets.rename import rename_preset as _rename_preset_op
from tai42_skeleton.operations.presets.validate import validate_preset as _validate_preset_op
from tai42_skeleton.operations.presets.validate import validate_version as _validate_version_op
from tai42_skeleton.operations.presets.versions import rollback_preset as _rollback_preset_op
from tai42_skeleton.operations.presets.versions import save_version as _save_version_op
from tai42_skeleton.operations.presets.versions import set_preset_version_tags as _set_preset_version_tags_op

#: The presets family's door.
API_PRESETS_DOOR = DoorDeclaration(
    name="api:presets",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page="presets",
    owner=__name__,
)
register_door(API_PRESETS_DOOR)

# -- request-body readers (HTTP-edge parsing; raise the byte-stable 400) ------


def _require_str(body: dict[str, Any], field: str) -> str:
    value = body.get(field)
    if not isinstance(value, str):
        raise BadRequestError(f"body must contain a string {field!r}")
    return value


def _optional_str(body: dict[str, Any], field: str) -> str | None:
    value = body.get(field)
    if value is not None and not isinstance(value, str):
        raise BadRequestError(f"{field!r} must be a string")
    return value


def _optional_dict(body: dict[str, Any], field: str) -> dict[str, Any]:
    value = body.get(field, {})
    if not isinstance(value, dict):
        raise BadRequestError(f"{field!r} must be a JSON object")
    return value


# -- HTTP-edge extractors (validate the body; produce the op's flat kwargs) ----


def _create_fields(body: dict[str, Any]) -> dict[str, Any]:
    """The create body's fields as the create and its dry run both read them; ``description`` is each door's own."""
    return {
        "name": _require_str(body, "name"),
        "base_tool": _require_str(body, "base_tool"),
        "fixed_kwargs": _optional_dict(body, "fixed_kwargs"),
        "extensions": body.get("extensions", []),
        "output_schema": read_output_schema(body.get("output_schema")),
        "input_schema": read_input_schema(body.get("input_schema")),
        "input_map": read_input_map(body.get("input_map")),
        "output_map": read_output_map(body.get("output_map")),
        "state_binding": read_state_binding(body.get("state_binding")),
        "conversions": body.get("conversions"),
    }


async def _extract_create(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    refuse_unknown_fields(body, PresetCreate.model_fields, "preset create")
    return {**_create_fields(body), "description": _require_str(body, "description")}


async def _extract_validate(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    refuse_unknown_fields(body, PresetValidate.model_fields, "preset validate")
    return {**_create_fields(body), "description": _optional_str(body, "description")}


#: The version fields ``null`` clears, each with its reader; one the body leaves out is left out of the arguments too.
_CLEARABLE_READERS: dict[str, Callable[[Any], Any]] = {
    "output_schema": read_output_schema,
    "input_schema": read_input_schema,
    "input_map": read_input_map,
    "output_map": read_output_map,
    "state_binding": read_state_binding,
}


def _version_fields(body: dict[str, Any]) -> dict[str, Any]:
    """The version body's fields as the save and its dry run both read them; an absent field carries forward."""
    refuse_unknown_fields(body, PresetVersionSave.model_fields, "preset version")
    fixed_kwargs = body.get("fixed_kwargs")
    if fixed_kwargs is not None and not isinstance(fixed_kwargs, dict):
        raise BadRequestError("'fixed_kwargs' must be a JSON object")
    fields: dict[str, Any] = {
        "fixed_kwargs": fixed_kwargs,
        "extensions": read_edit_extensions("extensions" in body, body.get("extensions")),
        "conversions": body.get("conversions"),
    }
    # An explicit ``null`` description is refused: a preset always has one.
    if "description" in body:
        fields["description"] = _version_description(body["description"])
    for field, read in _CLEARABLE_READERS.items():
        if field in body:
            fields[field] = read(body[field])
    return fields


def _version_description(value: Any) -> str:
    if not isinstance(value, str):
        raise BadRequestError("'description' must be a string")
    return value


async def _extract_save_version(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    fields = _version_fields(body)
    if not body:
        named = ", ".join(repr(field) for field in PresetVersionSave.model_fields)
        raise BadRequestError(f"body must provide at least one of {named}")
    return fields


async def _extract_validate_version(request: Request) -> dict[str, Any]:
    return _version_fields(await read_json_object(request))


async def _extract_rollback(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    return {"version": require_body_int(body, "version")}


async def _extract_rename(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    return {"new_name": _require_str(body, "new_name")}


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

validate_version = register_operation_route(
    tai42_app,
    operation_metadata_of(_validate_version_op),
    door=API_PRESETS_DOOR.name,
    path="/api/presets/{name}/versions/validate",
    method="POST",
    context_extractor=_extract_validate_version,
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
