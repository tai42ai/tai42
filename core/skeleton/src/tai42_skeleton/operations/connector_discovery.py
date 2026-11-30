"""Looking an MCP server's sign-in up for the marketplace's connector routes, and its refusals.

The address check (``https``, ``http`` only on a loopback host, no credentials, no fragment), the
discovery whose failure is a ``400`` naming the failed step in plain words, the deployment's callback
on an origin a sign-in can start from, and whether this deployment's client-identity document can
serve a login.
"""

from __future__ import annotations

from tai42_kit.db import component_store_configured

from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth import client_document, discovery, redirect
from tai42_skeleton.connectors.oauth.discovery import DiscoveredAuthorization, DiscoveryStep, OAuthDiscoveryError
from tai42_skeleton.db import SKELETON_COMPONENT, not_configured_message
from tai42_skeleton.marketplace.address_items import check_server_url
from tai42_skeleton.operations import BadRequestError, NotSupportedError

NOT_CONFIGURED_CODE = "connectors-not-configured"

_DISCOVERY_FAILED_CODE = "connector-discovery-failed"

# What each failed discovery step means, in plain words.
_STEP_MESSAGES: dict[DiscoveryStep, str] = {
    "challenge": "the server could not be reached",
    "resource-metadata": (
        "the server publishes no OAuth metadata; a server without sign-in can be added as a plain MCP server instead"
    ),
    "resource-mismatch": "the server's metadata names a different resource",
    "authorization-server-metadata": "the server's sign-in service publishes no usable OAuth metadata",
    "issuer-mismatch": "the sign-in service named by the server does not match its metadata",
    "pkce-unsupported": "the server's sign-in service does not support PKCE (S256)",
    "url-refused": (
        "an address was refused by the outbound URL guard; set TAI_URL_GUARD_ALLOW_CIDRS to admit a private range"
    ),
}


def require_connector_store() -> None:
    """Refuse with the named 501 ``connectors-not-configured`` while the connector store is not configured."""
    if not component_store_configured(SKELETON_COMPONENT):
        raise NotSupportedError(not_configured_message("connector store"), extra={"code": NOT_CONFIGURED_CODE})


def checked_address(address: str) -> str:
    """``address`` when it may be looked up, else a ``400`` naming why."""
    try:
        return check_server_url(address)
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc


def discovery_refusal(exc: OAuthDiscoveryError) -> BadRequestError:
    """The ``400`` a failed discovery answers: the step in plain words, with the discovery's own text."""
    return BadRequestError(
        f"{_STEP_MESSAGES[exc.step]} ({exc})", extra={"code": _DISCOVERY_FAILED_CODE, "step": exc.step}
    )


async def discover_or_refuse(url: str, *, bound_issuer: str | None = None) -> DiscoveredAuthorization:
    """The sign-in the server at ``url`` lists, freshly discovered; a failure is :func:`discovery_refusal`."""
    try:
        return await discovery.discover(url, fresh=True, bound_issuer=bound_issuer)
    except OAuthDiscoveryError as exc:
        raise discovery_refusal(exc) from exc


def redirect_uri_for(origin: str | None) -> str | None:
    """The deployment's callback on ``origin`` when a sign-in can start from it, else ``None``."""
    if origin is None:
        return None
    try:
        redirect.validate_origin_allowed(origin)
        return oauth_client.validate_redirect_uri(redirect.callback_uri(origin))
    except oauth_client.RedirectUriNotAllowedError:
        return None


def document_client(found: DiscoveredAuthorization, origin: str | None) -> bool:
    """Whether this deployment's client-identity document can serve a login from ``origin``."""
    return found.client_id_document_supported and origin is not None and client_document.eligible(origin)
