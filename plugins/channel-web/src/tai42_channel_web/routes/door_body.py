"""The JSON body a visitor's door acts on, read only past the checks that stand ahead of it."""

from __future__ import annotations

from pydantic import BaseModel, ValidationError
from starlette.requests import Request
from starlette.responses import Response

from tai42_channel_web.routes.envelope import _body_refusal, _error, _json_body
from tai42_channel_web.routes.session_access import _CROSS_ORIGIN, _CROSS_ORIGIN_CODE, _store_off
from tai42_channel_web.session import is_cross_origin
from tai42_channel_web.settings import web_settings


async def door_body[BodyT: BaseModel](request: Request, model: type[BodyT]) -> BodyT | Response:
    """The request's body as ``model``, or the refusal of its origin, of an unconfigured store or of the body."""
    if is_cross_origin(request):
        return _error(_CROSS_ORIGIN, 403, _CROSS_ORIGIN_CODE)
    off = _store_off()
    if off is not None:
        return off
    raw, refusal = await _json_body(request, web_settings())
    if refusal is not None:
        return refusal
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        return _error(_body_refusal(model, exc), 422)
