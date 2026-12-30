"""jq library HTTP surface (AUTHED), thin adapters over ``tai42_skeleton.operations.jq_library``.

- ``GET  /api/jq-library/files``               — the files in the caller's reach.
- ``PUT  /api/jq-library/files``               — the caller's own as a whole, ``{"files": {"<key>.jq": "<text>"}}``.
- ``POST /api/jq-library/files/{key}/share``   — share one, its owner's act.
- ``POST /api/jq-library/files/{key}/unshare`` — return one to private, its owner's act.

Success bodies are ``{"data": ...}``; failures are ``{"error": "<message>"}``.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations import operation_metadata_of, register_operation_route
from tai42_skeleton.operations.adapter import read_json_object, refuse_unknown_fields
from tai42_skeleton.operations.jq_library import JqLibraryFilesPut
from tai42_skeleton.operations.jq_library import list_jq_library_files as _list_jq_library_files_op
from tai42_skeleton.operations.jq_library import put_jq_library_files as _put_jq_library_files_op
from tai42_skeleton.operations.jq_library import share_jq_library_file as _share_jq_library_file_op
from tai42_skeleton.operations.jq_library import unshare_jq_library_file as _unshare_jq_library_file_op


async def _extract_files(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    refuse_unknown_fields(body, JqLibraryFilesPut.model_fields, "jq library files")
    return {"files": body.get("files")}


#: The jq library family's door: a write removing a file reads the template-delete referees, whose backend reads
#: dispatch their tools.
API_JQ_LIBRARY_DOOR = DoorDeclaration(
    name="api:jq-library",
    identity="caller",
    thread="one-shot",
    may_start=("tool-run",),
    studio_page=None,
    owner=__name__,
)
register_door(API_JQ_LIBRARY_DOOR)


list_jq_library_files = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_jq_library_files_op),
    door=API_JQ_LIBRARY_DOOR.name,
    path="/api/jq-library/files",
    method="GET",
    action="read",
)

put_jq_library_files = register_operation_route(
    tai42_app,
    operation_metadata_of(_put_jq_library_files_op),
    door=API_JQ_LIBRARY_DOOR.name,
    path="/api/jq-library/files",
    method="PUT",
    context_extractor=_extract_files,
    action="write",
)

share_jq_library_file = register_operation_route(
    tai42_app,
    operation_metadata_of(_share_jq_library_file_op),
    door=API_JQ_LIBRARY_DOOR.name,
    path="/api/jq-library/files/{key:path}/share",
    method="POST",
    action="write",
)

unshare_jq_library_file = register_operation_route(
    tai42_app,
    operation_metadata_of(_unshare_jq_library_file_op),
    door=API_JQ_LIBRARY_DOOR.name,
    path="/api/jq-library/files/{key:path}/unshare",
    method="POST",
    action="write",
)
