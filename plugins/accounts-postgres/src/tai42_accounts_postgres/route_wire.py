"""The JSON wire of the plugin's routes: a request body parsed into its model, and the error envelope.

A failure answers ``{"error": "<message>"}`` with its status. A body that is not JSON is a
400; JSON that does not fit the route's model is a 422.
"""

from __future__ import annotations

from pydantic import BaseModel, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse


def error_response(message: str, status_code: int) -> JSONResponse:
    """The ``{"error": message}`` envelope with ``status_code``."""
    return JSONResponse({"error": message}, status_code=status_code)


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
    except ValidationError:
        return None, error_response("invalid request body", 422)
