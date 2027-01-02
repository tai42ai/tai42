"""The sign-in a connector's server lists, a failed discovery a ``400`` naming what failed in plain words."""

from __future__ import annotations

from collections.abc import Awaitable

from tai42_skeleton.connectors.oauth import discovery
from tai42_skeleton.connectors.oauth.discovery import (
    DiscoveredAuthorization,
    DiscoveryStep,
    OAuthDiscoveryError,
    ProtectedResource,
    ServerProbe,
)
from tai42_skeleton.operations.errors import BadRequestError

_DISCOVERY_FAILED_CODE = "connector-discovery-failed"

# What each failed discovery step means, in plain words, of the server's ``url`` and the failure's own ``detail``.
_STEP_MESSAGES: dict[DiscoveryStep, str] = {
    "challenge": "{url} did not answer: {detail}",
    "resource-metadata": "{url} publishes no sign-in: connect it with fields or with no credential",
    "resource-mismatch": "the server's metadata names a different resource ({detail})",
    "authorization-server-metadata": "the server's sign-in service publishes no usable OAuth metadata ({detail})",
    "issuer-mismatch": "the server does not list the sign-in service ({detail})",
    "pkce-unsupported": "the server's sign-in service does not support PKCE (S256) ({detail})",
    "url-refused": (
        "an address was refused by the outbound URL guard; set TAI_URL_GUARD_ALLOW_CIDRS to admit a private range "
        "({detail})"
    ),
}


async def _or_refuse[T](url: str, look_up: Awaitable[T]) -> T:
    """Await ``look_up`` of the server at ``url``; a failed discovery is a ``400`` naming what failed."""
    try:
        return await look_up
    except OAuthDiscoveryError as exc:
        raise BadRequestError(
            _STEP_MESSAGES[exc.step].format(url=url, detail=exc.detail),
            extra={"code": _DISCOVERY_FAILED_CODE, "step": exc.step},
        ) from exc


async def probe_or_refuse(url: str) -> ServerProbe:
    """The name of the server at ``url`` and the sign-in services it lists, if any, none of them asked."""
    return await _or_refuse(url, discovery.probe_server(url))


async def resource_or_refuse(url: str) -> ProtectedResource:
    """The sign-in services the server at ``url`` lists, freshly read and none of them asked."""
    return await _or_refuse(url, discovery.fetch_resource(url))


async def discover_or_refuse(
    url: str, *, bound_issuer: str | None = None, resource: ProtectedResource | None = None
) -> DiscoveredAuthorization:
    """The sign-in the server at ``url`` lists, freshly discovered.

    ``resource`` is what :func:`probe_or_refuse` or :func:`resource_or_refuse` has just read of the server,
    then not read again.
    """
    return await _or_refuse(url, discovery.discover(url, fresh=True, bound_issuer=bound_issuer, resource=resource))
