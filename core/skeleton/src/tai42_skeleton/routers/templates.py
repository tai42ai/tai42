"""Templates HTTP surface for the Studio templates feature.

AUTHED thin adapters over operations in ``tai42_skeleton.operations.templates``:

- ``GET  /api/templates``              — list template ids/paths.
- ``POST /api/template``               — fetch one template's content + schema.
- ``POST /api/upload-template``        — write a template.
- ``POST /api/delete-template``        — delete a template.
- ``POST /api/delete-template-dir``    — delete a template directory subtree.
- ``POST /api/render-template``        — render by id or inline content.
- ``POST /api/clear-templates-cache``  — drop the compile cache.

Success bodies are ``{"data": ...}``; failures are ``{"error": "<message>"}``. The
logical-key containment guard and the ``404``/``400``/``500`` error mapping live in
the operations (so the MCP tool edge and the CLI carry them too); each extractor
here only parses the request body, preserving the door's hand-authored malformed-body
``400`` messages that a plain request-model parse would answer ``422`` for.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_contract.template import TemplatedText
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import read_json_object, register_operation_route, validate_body
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.templates import clear_templates_cache as _clear_templates_cache_op
from tai42_skeleton.operations.templates import delete_template as _delete_template_op
from tai42_skeleton.operations.templates import delete_template_dir as _delete_template_dir_op
from tai42_skeleton.operations.templates import get_template as _get_template_op
from tai42_skeleton.operations.templates import list_templates as _list_templates_op
from tai42_skeleton.operations.templates import render_template as _render_template_op
from tai42_skeleton.operations.templates import upload_template as _upload_template_op

#: The templates family's door.
API_TEMPLATES_DOOR = DoorDeclaration(
    name="api:templates",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page="storage",
    owner=__name__,
)
register_door(API_TEMPLATES_DOOR)


async def _extract_fetch(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    return {"template_id": body.get("template_id")}


async def _extract_upload(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    return {"path": body.get("path"), "content": body.get("content")}


async def _extract_delete(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    return {"path": body.get("path")}


def _req_templated_text(body: dict, key: str) -> TemplatedText:
    """Parse a REQUIRED templated-text JSON object under ``key``.

    Maps a missing or malformed one (including the type's neither/both-source rule) to a loud
    ``400`` naming the field.
    """
    value = body.get(key)
    if not isinstance(value, dict):
        raise BadRequestError(f"{key!r} must be a templated-text JSON object with 'content' or 'id'")
    return validate_body(TemplatedText, value, f"templated text {key!r}")


async def _extract_render(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    return {"text": _req_templated_text(body, "text")}


list_templates = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_templates_op),
    door=API_TEMPLATES_DOOR.name,
    path="/api/templates",
    method="GET",
    action="read",
)

get_template = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_template_op),
    door=API_TEMPLATES_DOOR.name,
    path="/api/template",
    method="POST",
    context_extractor=_extract_fetch,
    action="write",
)

upload_template = register_operation_route(
    tai42_app,
    operation_metadata_of(_upload_template_op),
    door=API_TEMPLATES_DOOR.name,
    path="/api/upload-template",
    method="POST",
    context_extractor=_extract_upload,
    action="write",
)

delete_template = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_template_op),
    door=API_TEMPLATES_DOOR.name,
    path="/api/delete-template",
    method="POST",
    context_extractor=_extract_delete,
    action="write",
)

delete_template_dir = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_template_dir_op),
    door=API_TEMPLATES_DOOR.name,
    path="/api/delete-template-dir",
    method="POST",
    context_extractor=_extract_delete,
    action="write",
)

render_template = register_operation_route(
    tai42_app,
    operation_metadata_of(_render_template_op),
    door=API_TEMPLATES_DOOR.name,
    path="/api/render-template",
    method="POST",
    context_extractor=_extract_render,
    action="write",
)

clear_templates_cache = register_operation_route(
    tai42_app,
    operation_metadata_of(_clear_templates_cache_op),
    door=API_TEMPLATES_DOOR.name,
    path="/api/clear-templates-cache",
    method="POST",
    action="write",
)
