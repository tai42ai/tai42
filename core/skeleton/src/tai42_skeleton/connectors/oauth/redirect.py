"""Pure helpers for composing the OAuth callback redirect URI.

No import-time side effects (unlike the router): settings are read at call time, so it is safe
to import from anywhere.
"""

from __future__ import annotations

import logging

from starlette.requests import Request

from tai42_skeleton.connectors.oauth.client import RedirectUriNotAllowedError
from tai42_skeleton.connectors.settings import connector_engine_config
from tai42_skeleton.plugins.settings import hosted_ui_settings

logger = logging.getLogger(__name__)


def callback_uri(base: str) -> str:
    """The OAuth callback address on origin ``base``: the declared hosted-UI callback page.

    The sign-in redirects the popup back to this page on the originating deployment; the page
    reads the signed ``state`` and hands the code onward.
    """
    return f"{base}{hosted_ui_settings().oauth_callback_path}"


def callback_uris() -> list[str]:
    """The OAuth callback address on each origin of the redirect allow-list, in the operator's order."""
    return [callback_uri(origin) for origin in connector_engine_config().redirect_uri_allowlist_origins]


def _resolve_origin(request: Request) -> str:
    """This deployment's own origin, read at call time.

    From the browser Origin header (single-origin dev) then ``request.base_url`` (direct-API
    callers; needs uvicorn ``--proxy-headers`` behind a TLS proxy).
    """
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if origin and origin.startswith(("http://", "https://")):
        return origin
    return str(request.base_url).rstrip("/")


def compute_deployment_origin(request: Request) -> str:
    """The originating deployment's own origin, signed into the OAuth ``state``."""
    return _resolve_origin(request)


def validate_origin_allowed(origin: str) -> str:
    """Fail-closed check that ``origin`` is on the operator's redirect allow-list.

    The origin is signed into the OAuth ``state`` and the flow's callback is on it,
    so an off-list origin (e.g. a spoofed ``Origin`` header) must never be signed.
    Mirrors ``validate_redirect_uri``'s rule; raises
    :class:`RedirectUriNotAllowedError` when the origin is absent from the list.
    """
    allowlist = connector_engine_config().redirect_uri_allowlist_origins
    if origin not in allowlist:
        logger.warning("connectors: origin rejected (not in redirect allow-list)")
        raise RedirectUriNotAllowedError(f"origin {origin!r} is not in the redirect_uri allow-list")
    return origin
