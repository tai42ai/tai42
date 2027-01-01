"""A route that tells whether the worker answering it runs a session's holder, by the hold's token.

The session's record names its holder by that token alone, which names no worker: the worker whose answer equals the
record's token is the one that holds the session.
"""

from __future__ import annotations

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_skeleton.app.http import http_surface
from tai42_skeleton.app.route_registry.metadata import DeclaredRouteMetadata
from tai42_skeleton.operations.sessions.doors import API_SESSIONS_DOOR
from tai42_skeleton.sessions.actor.running_holders import held_here

from tai42_e2e_fixtures.session_holder_names import SESSION_HOLDER_PATH


class SessionHolder(BaseModel):
    """The token of the hold the answering worker's holder of the session has; ``None`` where it runs none."""

    token: str | None


@http_surface().custom_route(
    SESSION_HOLDER_PATH,
    door=API_SESSIONS_DOOR.name,
    methods=["GET"],
    summary="Read the token of the hold this worker has on a session",
    tags=["sessions"],
    response_model=SessionHolder,
    declared=DeclaredRouteMetadata(reload_gated=False, reads_body=False, error_statuses=(401,), success_status=200),
    action="read",
)
async def session_holder(request: Request) -> Response:
    """Answer the token of this worker's hold on the session."""
    holder = held_here(request.path_params["session_id"])
    answer = SessionHolder(token=None if holder is None else holder.held.token)
    return JSONResponse({"data": answer.model_dump()})


__all__ = ["session_holder"]
