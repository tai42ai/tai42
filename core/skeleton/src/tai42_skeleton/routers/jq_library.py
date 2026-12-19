"""jq library HTTP surface: ``PUT /api/jq-library/files`` (AUTHED).

A thin adapter over :func:`tai42_skeleton.operations.jq_library.put_jq_library_files`. The body is
``{"files": {"<key>.jq": "<text>", ...}}``, the whole set of uploaded library files. Success bodies are
``{"data": ...}``; failures are ``{"error": "<message>"}``.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations import operation_metadata_of, register_operation_route
from tai42_skeleton.operations.adapter import read_json_object
from tai42_skeleton.operations.jq_library import put_jq_library_files as _put_jq_library_files_op


async def _extract_files(request: Request) -> dict[str, Any]:
    return {"files": (await read_json_object(request)).get("files")}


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


put_jq_library_files = register_operation_route(
    tai42_app,
    operation_metadata_of(_put_jq_library_files_op),
    door=API_JQ_LIBRARY_DOOR.name,
    path="/api/jq-library/files",
    method="PUT",
    context_extractor=_extract_files,
    action="write",
)
