"""The JSON request body and error reply every route of the plugin shares."""

from __future__ import annotations

from pydantic import BaseModel, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse


def json_error(message: str, status_code: int) -> JSONResponse:
    """The ``{"error": message}`` reply with ``status_code``."""
    return JSONResponse({"error": message}, status_code=status_code)


async def parse_json_body[BodyT: BaseModel](
    request: Request, model_cls: type[BodyT]
) -> tuple[BodyT | None, JSONResponse | None]:
    """The request body as ``model_cls``, or the error reply.

    A body that is not JSON answers 400; one that does not validate answers 422.
    """
    try:
        body = await request.json()
    except ValueError:
        return None, json_error("invalid JSON body", 400)
    try:
        return model_cls.model_validate(body), None
    except ValidationError:
        return None, json_error("invalid request body", 422)
