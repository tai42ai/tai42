"""What the doors of a record a web route sets whole do: read it, replace it and clear it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from tai42_channel_web.routes.dtos import _IDENTITY_REQUIREMENT
from tai42_channel_web.routes.envelope import _body_refusal, _error, _invalid_body, _json_body, _ok
from tai42_channel_web.routes.gate_routes import _managed_identity
from tai42_channel_web.routes.session_access import _store_off
from tai42_channel_web.settings import web_settings


def _stored_route(request: Request) -> str | JSONResponse:
    """The web route the path names, or the refusal: its identity is unusable, or no store is configured."""
    identity = _managed_identity(request)
    if identity is None:
        return _error(_IDENTITY_REQUIREMENT, 422)
    off = _store_off()
    return identity if off is None else off


async def read_record[RecordT: BaseModel](
    request: Request,
    get: Callable[[str], Awaitable[RecordT | None]],
    payload: Callable[[RecordT], dict[str, Any]],
    none_set: str,
) -> Response:
    """The record ``get`` finds, as ``payload`` answers it; 404 with ``none_set`` when there is none."""
    identity = _stored_route(request)
    if isinstance(identity, JSONResponse):
        return identity
    record = await get(identity)
    if record is None:
        return _error(none_set, 404)
    return _ok(payload(record))


async def replace_record[RecordT: BaseModel](
    request: Request,
    model: type[RecordT],
    store: Callable[[str, RecordT], Awaitable[None]],
    payload: Callable[[RecordT], dict[str, Any]],
    check: Callable[[RecordT], object] | None = None,
) -> Response:
    """Store the body as the route's whole record and answer what is now stored.

    A body outside ``model``, or one ``check`` raises a ``ValueError`` for, answers 422 with the reason.
    """
    identity = _stored_route(request)
    if isinstance(identity, JSONResponse):
        return identity
    raw, refusal = await _json_body(request, web_settings())
    if refusal is not None:
        return refusal
    try:
        record = model.model_validate(raw)
    except ValidationError as exc:
        return _error(_body_refusal(model, exc), 422)
    if check is not None:
        try:
            check(record)
        except ValueError as exc:
            return _error(_invalid_body(str(exc)), 422)
    await store(identity, record)
    return _ok(payload(record))


async def clear_record(request: Request, clear: Callable[[str], Awaitable[bool]], none_set: str) -> Response:
    """Delete the route's record; 404 with ``none_set`` when there is none."""
    identity = _stored_route(request)
    if isinstance(identity, JSONResponse):
        return identity
    if not await clear(identity):
        return _error(none_set, 404)
    return _ok({"status": "cleared"})
