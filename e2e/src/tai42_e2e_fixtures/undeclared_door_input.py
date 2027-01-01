"""A route whose handler writes a session's input under a door the registry does not hold.

The route itself is declared under ``api:sessions``; its handler swaps the request's door context
for :data:`UNDECLARED_DOOR` before it calls the sessions operation's input act, as a code path that
bypassed its door would, so the input seam's refusal is reached over HTTP.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.errors import OperationError
from tai42_contract.sessions import SessionInput
from tai42_skeleton.app.http import http_surface
from tai42_skeleton.app.route_registry.metadata import DeclaredRouteMetadata
from tai42_skeleton.operations.response_models.sessions import InputAccepted
from tai42_skeleton.operations.sessions import send_session_input
from tai42_skeleton.operations.sessions.doors import API_SESSIONS_DOOR
from tai42_skeleton.states.context import current_state_context, state_context

from tai42_e2e_fixtures.undeclared_door_names import UNDECLARED_DOOR, UNDECLARED_DOOR_INPUT_PATH


@http_surface().custom_route(
    UNDECLARED_DOOR_INPUT_PATH,
    door=API_SESSIONS_DOOR.name,
    methods=["POST"],
    summary="Write a session input under a door the registry does not hold",
    tags=["sessions"],
    request_model=SessionInput,
    response_model=InputAccepted,
    declared=DeclaredRouteMetadata(
        reload_gated=False, reads_body=True, error_statuses=(400, 401, 500), success_status=200
    ),
    action="write",
)
async def undeclared_door_input(request: Request) -> Response:
    """Send the body as an input of the session under :data:`UNDECLARED_DOOR`."""
    body = SessionInput.model_validate(await request.json())
    entered = current_state_context()
    if entered is None:
        raise RuntimeError(f"{UNDECLARED_DOOR_INPUT_PATH} entered under no door context")
    try:
        with state_context(entered.model_copy(update={"door": UNDECLARED_DOOR})):
            accepted = await send_session_input(
                request.path_params["session_id"], text=body.text, attachments=list(body.attachments)
            )
    except OperationError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    return JSONResponse({"data": accepted})


__all__ = ["undeclared_door_input"]
