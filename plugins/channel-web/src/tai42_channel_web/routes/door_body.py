"""The JSON body a visitor's door acts on, read only past the checks that stand ahead of it."""

from __future__ import annotations

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import Response

from tai42_channel_web.routes.envelope import _model_body
from tai42_channel_web.routes.session_access import _visitor_refusal


async def door_body[BodyT: BaseModel](request: Request, model: type[BodyT]) -> BodyT | Response:
    """The request's body as ``model``, or the refusal of its origin, of an unconfigured store or of the body."""
    refusal = _visitor_refusal(request)
    if refusal is not None:
        return refusal
    return await _model_body(request, model)
