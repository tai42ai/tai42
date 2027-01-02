"""HTTP routes for the sessions family — ``/api/sessions*`` (all AUTHED), the door ``api:sessions``.

Thin adapters over :mod:`tai42_skeleton.operations.sessions`: open, list, get, input, stop, close,
the version move, the fork and the rewind. The attach, ``GET /api/sessions/{session_id}/events``, is an SSE
stream and the files door carries raw bytes and tar streams (transport-shaped), so they stay handlers over
:mod:`tai42_skeleton.sessions.attach` and :mod:`tai42_skeleton.operations.sessions.session_files`.
"""

from __future__ import annotations

from pydantic import RootModel
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from tai42_contract.app import tai42_app
from tai42_contract.errors import OperationError
from tai42_kit.sandbox.settings import sandbox_settings

from tai42_skeleton.app.http import http_surface
from tai42_skeleton.app.route_registry.metadata import DeclaredRouteMetadata
from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import NotFoundError
from tai42_skeleton.operations.response_models.sessions import FilePut
from tai42_skeleton.operations.sessions import close_session as _close_session_op
from tai42_skeleton.operations.sessions import fork_session as _fork_session_op
from tai42_skeleton.operations.sessions import get_session as _get_session_op
from tai42_skeleton.operations.sessions import list_sessions as _list_sessions_op
from tai42_skeleton.operations.sessions import move_session_version as _move_session_version_op
from tai42_skeleton.operations.sessions import open_session as _open_session_op
from tai42_skeleton.operations.sessions import rewind_session as _rewind_session_op
from tai42_skeleton.operations.sessions import send_session_input as _send_session_input_op
from tai42_skeleton.operations.sessions import session_files as files
from tai42_skeleton.operations.sessions import stop_session as _stop_session_op
from tai42_skeleton.operations.sessions.doors import API_SESSIONS_DOOR
from tai42_skeleton.operations.sessions.session_views import reached_session
from tai42_skeleton.sessions.attach import AttachRefusedError, attach_frames, parse_last_event_id

_DOOR = API_SESSIONS_DOOR.name
_STREAM_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"}

open_session = register_operation_route(
    tai42_app, operation_metadata_of(_open_session_op), door=_DOOR, path="/api/sessions", method="POST", action="write"
)
list_sessions = register_operation_route(
    tai42_app, operation_metadata_of(_list_sessions_op), door=_DOOR, path="/api/sessions", method="GET", action="read"
)
get_session = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_session_op),
    door=_DOOR,
    path="/api/sessions/{session_id}",
    method="GET",
    action="read",
)
send_session_input = register_operation_route(
    tai42_app,
    operation_metadata_of(_send_session_input_op),
    door=_DOOR,
    path="/api/sessions/{session_id}/input",
    method="POST",
    action="write",
)
stop_session = register_operation_route(
    tai42_app,
    operation_metadata_of(_stop_session_op),
    door=_DOOR,
    path="/api/sessions/{session_id}/stop",
    method="POST",
    action="write",
)
close_session = register_operation_route(
    tai42_app,
    operation_metadata_of(_close_session_op),
    door=_DOOR,
    path="/api/sessions/{session_id}/close",
    method="POST",
    action="write",
)
move_session_version = register_operation_route(
    tai42_app,
    operation_metadata_of(_move_session_version_op),
    door=_DOOR,
    path="/api/sessions/{session_id}/agent-version",
    method="POST",
    action="write",
)
rewind_session = register_operation_route(
    tai42_app,
    operation_metadata_of(_rewind_session_op),
    door=_DOOR,
    path="/api/sessions/{session_id}/rewind",
    method="POST",
    action="write",
)

fork_session = register_operation_route(
    tai42_app,
    operation_metadata_of(_fork_session_op),
    door=_DOOR,
    path="/api/sessions/{session_id}/fork",
    method="POST",
    action="write",
)


@http_surface().custom_route(
    "/api/sessions/{session_id}/events",
    door=_DOOR,
    methods=["GET"],
    summary="Attach to a session's events",
    tags=["sessions"],
    response_model=None,
    no_body_reason="Session attach: SSE StreamingResponse (text/event-stream)",
    success_media_types={"GET": ("text/event-stream",)},
    declared=DeclaredRouteMetadata(
        reload_gated=False, reads_body=False, error_statuses=(400, 401, 404, 409), success_status=200
    ),
    action="read",
)
async def attach_session(request: Request) -> Response:
    """Replay the session's log from the start or after ``Last-Event-ID``, then stream it live."""
    session_id = request.path_params["session_id"]
    try:
        record = await reached_session(session_id)
        after = await parse_last_event_id(session_id, request.headers.get("last-event-id"))
    except NotFoundError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except AttachRefusedError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    return StreamingResponse(
        attach_frames(request, record, after), media_type="text/event-stream", headers=_STREAM_HEADERS
    )


_TAR = "application/x-tar"

#: The files put's body bound, the one bound of a transfer, declared to the body-limit middleware; read at the
#: router's import, which every epoch build repeats after its settings reset.
_PUT_FILE_MAX_BYTES = sandbox_settings().put_file_max_bytes


class FileBody(RootModel[bytes]):
    """A files put's body: the file's raw bytes, or a tar stream rooted at the directory's content."""


def _error(message: str, status_code: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


@http_surface().custom_route(
    "/api/sessions/{session_id}/files/{path:path}",
    door=_DOOR,
    methods=["PUT"],
    summary="Put a file into a session's workspace",
    tags=["sessions"],
    response_model=FilePut,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=True,
        error_statuses=(400, 401, 404, 409, 413, 501, 503),
        success_status=200,
        max_body_bytes=_PUT_FILE_MAX_BYTES,
        max_body_refusal=files.transfer_over_bound(_PUT_FILE_MAX_BYTES),
        request_models_by_media_type={"application/octet-stream": FileBody, _TAR: FileBody},
    ),
    action="write",
)
async def put_session_file(request: Request) -> Response:
    """Write the body at ``path`` in the session's workspace; a tar body is unpacked there."""
    session_id = request.path_params["session_id"]
    path = request.path_params["path"]
    directory = request.headers.get("content-type", "").split(";", 1)[0].strip() == _TAR
    try:
        await reached_session(session_id)
        data = await request.body()
        written = await files.put_session_file(session_id, path, data, directory=directory)
    except OperationError as exc:
        return _error(exc.message, exc.status)
    return JSONResponse({"data": written})


@http_surface().custom_route(
    "/api/sessions/{session_id}/files/{path:path}",
    door=_DOOR,
    methods=["GET"],
    summary="Get a file, a directory or a listing from a session's workspace",
    tags=["sessions"],
    response_model=None,
    no_body_reason="Session files get: raw bytes, a tar stream, or with Accept application/json the listing",
    success_media_types={"GET": ("application/octet-stream", _TAR, "application/json")},
    declared=DeclaredRouteMetadata(
        reload_gated=False, reads_body=False, error_statuses=(400, 401, 404, 409, 501, 503), success_status=200
    ),
    action="read",
)
async def get_session_file(request: Request) -> Response:
    """The workspace ``path``: a file's bytes, a directory as tar, or with ``Accept: application/json`` its listing."""
    session_id = request.path_params["session_id"]
    path = request.path_params["path"]
    try:
        if "application/json" in request.headers.get("accept", ""):
            entries = await files.list_session_files(session_id, path)
            listing = [entry.model_dump(mode="json") for entry in entries]
            return JSONResponse({"data": {"entries": listing}})
        read = await files.get_session_file(session_id, path)
    except OperationError as exc:
        return _error(exc.message, exc.status)
    return Response(content=read.content, media_type=_TAR if read.directory else "application/octet-stream")


__all__ = [
    "attach_session",
    "close_session",
    "fork_session",
    "get_session",
    "get_session_file",
    "list_sessions",
    "move_session_version",
    "open_session",
    "put_session_file",
    "rewind_session",
    "send_session_input",
    "stop_session",
]
