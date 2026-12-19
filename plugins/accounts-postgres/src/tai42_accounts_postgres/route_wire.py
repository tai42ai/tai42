"""The JSON wire of the plugin's routes: a request body parsed into its model, and the error envelope.

A failure answers ``{"error": "<message>"}`` with its status. A body that is not JSON is a
400; JSON that does not fit the route's model is a 422 whose ``fields`` name each failing member, never its value.
"""

from __future__ import annotations

from pydantic import BaseModel, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from tai42_kit.model_refusals import validation_error_fields


def error_response(message: str, status_code: int, **extra: object) -> JSONResponse:
    """The ``{"error": message, **extra}`` envelope with ``status_code``."""
    return JSONResponse({"error": message, **extra}, status_code=status_code)


async def parse_body[BodyT: BaseModel](
    request: Request, model_cls: type[BodyT]
) -> tuple[BodyT | None, JSONResponse | None]:
    """The request body validated as ``model_cls``, or the error response that refuses it."""
    try:
        body = await request.json()
    except ValueError:
        return None, error_response("invalid JSON body", 400)
    try:
        return model_cls.model_validate(body), None
    except ValidationError as exc:
        return None, error_response("invalid request body", 422, fields=validation_error_fields(exc))
