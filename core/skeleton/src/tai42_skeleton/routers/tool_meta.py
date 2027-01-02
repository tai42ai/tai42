"""HTTP routes for the tool-metadata overlay — ``/api/tool-meta*`` (all AUTHED).

Thin adapters over the operations in :mod:`tai42_skeleton.operations.tool_meta` —
no overlay logic lives here. Each folder door parses and validates its body at
the HTTP edge into the operation's flat arguments (an explicit 400 surface); the
operation owns the store.

The overlay upsert is a MERGE-PATCH (RFC-7396): the extractor forwards the body as
it was sent, so a field's ABSENCE (unchanged) is told apart from a present-null
(clear), and the operation checks its fields.

The doors:

* ``GET  /api/tool-meta`` — the overlay (folders + the rows of the tools the caller reaches).
* ``PATCH  /api/tool-meta/tools/{tool_name}`` — merge-patch a tool's overlay.
* ``DELETE /api/tool-meta/tools/{tool_name}`` — drop a tool's overlay row (idempotent).
* ``POST /api/tool-meta/folders`` — create a folder.
* ``POST /api/tool-meta/folders/{folder_id}/rename`` — rename a folder.
* ``POST /api/tool-meta/folders/{folder_id}/move`` — re-parent a folder.
* ``DELETE /api/tool-meta/folders/{folder_id}`` — delete an empty folder.

Success bodies are ``{"data": ...}``; failures are ``{"error": "<message>"}``.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import read_json_object, register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.tool_meta import (
    create_folder as _create_folder_op,
)
from tai42_skeleton.operations.tool_meta import (
    delete_folder as _delete_folder_op,
)
from tai42_skeleton.operations.tool_meta import (
    delete_tool_meta as _delete_tool_meta_op,
)
from tai42_skeleton.operations.tool_meta import (
    list_tool_meta as _list_tool_meta_op,
)
from tai42_skeleton.operations.tool_meta import (
    move_folder as _move_folder_op,
)
from tai42_skeleton.operations.tool_meta import (
    rename_folder as _rename_folder_op,
)
from tai42_skeleton.operations.tool_meta import (
    upsert_tool_meta as _upsert_tool_meta_op,
)

#: The tool-meta family's door.
API_TOOL_META_DOOR = DoorDeclaration(
    name="api:tool-meta",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(API_TOOL_META_DOOR)

# -- request-body readers (HTTP-edge parsing; raise the byte-stable 400) ------


def _require_str(body: dict[str, Any], field: str) -> str:
    value = body.get(field)
    if not isinstance(value, str) or not value:
        raise BadRequestError(f"body must contain a non-empty string {field!r}")
    return value


def _opt_str_or_null(body: dict[str, Any], field: str) -> str | None:
    """A field that must be a string or ``null`` when present; ``null`` (or absent) reads as ``None``."""
    value = body.get(field)
    if value is not None and not isinstance(value, str):
        raise BadRequestError(f"{field!r} must be a string or null")
    return value


# -- HTTP-edge extractors -----------------------------------------------------


async def _extract_upsert(request: Request) -> dict[str, Any]:
    return {"patch": await read_json_object(request)}


async def _extract_folder_create(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    return {"name": _require_str(body, "name"), "parent_id": _opt_str_or_null(body, "parent_id")}


async def _extract_folder_rename(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    return {"name": _require_str(body, "name")}


async def _extract_folder_move(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    return {"parent_id": _opt_str_or_null(body, "parent_id")}


# -- route registrations (thin adapters over the operations) -----------------


list_tool_meta = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_tool_meta_op),
    door=API_TOOL_META_DOOR.name,
    path="/api/tool-meta",
    method="GET",
    action="read",
)

upsert_tool_meta = register_operation_route(
    tai42_app,
    operation_metadata_of(_upsert_tool_meta_op),
    door=API_TOOL_META_DOOR.name,
    path="/api/tool-meta/tools/{tool_name}",
    method="PATCH",
    context_extractor=_extract_upsert,
    action="write",
)

delete_tool_meta = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_tool_meta_op),
    door=API_TOOL_META_DOOR.name,
    path="/api/tool-meta/tools/{tool_name}",
    method="DELETE",
    action="write",
)

create_folder = register_operation_route(
    tai42_app,
    operation_metadata_of(_create_folder_op),
    door=API_TOOL_META_DOOR.name,
    path="/api/tool-meta/folders",
    method="POST",
    context_extractor=_extract_folder_create,
    action="write",
)

rename_folder = register_operation_route(
    tai42_app,
    operation_metadata_of(_rename_folder_op),
    door=API_TOOL_META_DOOR.name,
    path="/api/tool-meta/folders/{folder_id}/rename",
    method="POST",
    context_extractor=_extract_folder_rename,
    action="write",
)

move_folder = register_operation_route(
    tai42_app,
    operation_metadata_of(_move_folder_op),
    door=API_TOOL_META_DOOR.name,
    path="/api/tool-meta/folders/{folder_id}/move",
    method="POST",
    context_extractor=_extract_folder_move,
    action="write",
)

delete_folder = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_folder_op),
    door=API_TOOL_META_DOOR.name,
    path="/api/tool-meta/folders/{folder_id}",
    method="DELETE",
    action="write",
)
