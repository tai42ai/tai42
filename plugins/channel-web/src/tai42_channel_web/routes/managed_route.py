"""What a management door reads first: the web route its path names."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse

from tai42_channel_web.routes.dtos import _IDENTITY_REQUIREMENT, _clean_identity
from tai42_channel_web.routes.envelope import _error
from tai42_channel_web.routes.session_access import _store_off


def managed_route(request: Request) -> str | JSONResponse:
    """The web route the path names, or the refusal: its identity is unusable, or no store is configured."""
    identity = _clean_identity(request.path_params["identity"])
    if identity is None:
        return _error(_IDENTITY_REQUIREMENT, 422)
    off = _store_off()
    return identity if off is None else off
