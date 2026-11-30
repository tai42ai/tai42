"""The vendor app of an installed item's connector: the deployment's own registration at the vendor.

Four administrator-only operations under the marketplace's door, ``{item}`` the installed item's name
and ``{connector}`` the id of the connector it ships: the vendor app's ``PUT``, ``GET`` (never the
secret: ``secret_set``) and ``DELETE``, and its discovery. One store, the sealed client store's manual
row, holds the vendor app of every connector whose ways include ``oauth`` — shipped by an installed
item or created from an address alike. Each refuses with the named 501 ``connectors-not-configured``
while the connector store is not configured. The client secret is never logged, never answered and
never written to the manifest.
"""

from __future__ import annotations

import logging
from typing import Any

from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import VendorAppDiscoveryView, VendorAppRequest, VendorAppView
from tai42_contract.connectors.providers import OAuthSignIn

from tai42_skeleton.connectors.oauth import discovery
from tai42_skeleton.connectors.oauth.client import ClientAuthMethod
from tai42_skeleton.connectors.oauth.discovery import DiscoveredAuthorization
from tai42_skeleton.connectors.providers.registry import get_connector
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.connectors.store.client_store import ConnectorStoreNotConfiguredError
from tai42_skeleton.operations import BadRequestError, NotFoundError, NotSupportedError, operation
from tai42_skeleton.operations.connector_discovery import (
    NOT_CONFIGURED_CODE,
    discover_or_refuse,
    document_client,
    redirect_uri_for,
    require_connector_store,
)

logger = logging.getLogger(__name__)

# The code a vendor-app refusal carries when no sign-in service was chosen for the credentials;
# ``extra`` names the ones the server lists.
_ISSUER_REQUIRED_CODE = "connector-client-issuer-required"

_SECRET_METHODS: tuple[ClientAuthMethod, ...] = ("client_secret_post", "client_secret_basic")


def _vendor_app_connector(item: str, connector: str) -> tuple[InstalledConnector, OAuthSignIn]:
    """The installed connector ``item`` ships under ``connector``, and its sign-in; ``404`` / ``400`` otherwise."""
    try:
        entry = get_connector(connector)
    except KeyError:
        entry = None
    if entry is None or entry.item != item:
        raise NotFoundError(f"no installed item {item} ships connector {connector}")
    sign_in = entry.connector.sign_in
    if sign_in is None:
        raise BadRequestError(f"connector {connector} takes no vendor app: none of its ways is oauth")
    return entry, sign_in


def _listed(found: DiscoveredAuthorization, issuer: str) -> str | None:
    """The server's own spelling of ``issuer`` when it lists it, else ``None``."""
    return next((server for server in found.authorization_servers if discovery.same_issuer(server, issuer)), None)


def _client_method(
    requested: ClientAuthMethod | None, has_secret: bool, advertised: tuple[str, ...] | None
) -> ClientAuthMethod:
    """The token-endpoint authentication method the vendor app is stored with.

    The requested one, else the first of ``client_secret_post`` / ``client_secret_basic`` the server
    lists when there is a secret (``client_secret_post`` when it lists none), else ``none``. Refused
    when it does not fit the secret, or when the server lists methods and not this one.
    """
    method: ClientAuthMethod
    if requested is not None:
        if (requested == "none") == has_secret:
            need = "a method other than 'none'" if has_secret else "'none'"
            raise BadRequestError(f"credentials {'with' if has_secret else 'without'} a secret need {need}")
        method = requested
    elif has_secret:
        listed: list[ClientAuthMethod] = [m for m in _SECRET_METHODS if advertised and m in advertised]
        method = listed[0] if listed else "client_secret_post"
    else:
        method = "none"
    if advertised and method not in advertised:
        raise BadRequestError(
            f"the sign-in service does not accept the authentication method {method!r}; "
            f"it lists: {', '.join(advertised)}"
        )
    return method


async def _chosen_issuer(
    entry: InstalledConnector, sign_in: OAuthSignIn, requested: str | None
) -> tuple[str, tuple[str, ...] | None]:
    """The sign-in service the vendor app belongs to, and the authentication methods it lists.

    A declared sign-in's one issuer (``requested`` must name it); a discovered sign-in's server lists
    them: ``requested`` names one, else the vendor app already stored names one it still lists; with
    neither, a ``400`` ``connector-client-issuer-required`` naming the listed ones.
    """
    if sign_in.issuer is not None:
        if requested is not None and not discovery.same_issuer(requested, sign_in.issuer):
            raise BadRequestError(
                f"the server does not list the sign-in service {requested!r}; it lists: {sign_in.issuer}",
                extra={"issuers": [sign_in.issuer]},
            )
        return sign_in.issuer, None
    url = entry.connector.discovery_url
    found = await discover_or_refuse(url)
    listed = list(found.authorization_servers)
    if requested is not None:
        chosen = _listed(found, requested)
        if chosen is None:
            raise BadRequestError(
                f"the server does not list the sign-in service {requested!r}; it lists: {', '.join(listed)}",
                extra={"issuers": listed},
            )
    else:
        stored_issuer = await client_store.active_client_store().manual_issuer(entry.connector.id)
        chosen = None if stored_issuer is None else _listed(found, stored_issuer)
        if chosen is None:
            raise BadRequestError(
                "choose the sign-in service these credentials belong to; the server lists: " + ", ".join(listed),
                extra={"code": _ISSUER_REQUIRED_CODE, "issuers": listed},
            )
    metadata = (
        found if discovery.same_issuer(found.issuer, chosen) else await discover_or_refuse(url, bound_issuer=chosen)
    )
    return chosen, metadata.token_endpoint_auth_methods_supported


async def _view(connector: str, item: str) -> dict[str, Any]:
    stored = await client_store.active_client_store().manual(connector)
    if stored is None:
        raise NotFoundError(f"connector {connector} of {item} has no vendor app")
    return VendorAppView(
        client_id=stored.client_id,
        token_endpoint_auth_method=stored.auth_method,
        issuer=stored.issuer,
        secret_set=stored.client_secret is not None,
    ).model_dump(mode="json")


@operation(
    summary="Set the vendor app of an installed item's connector",
    tags=["marketplace"],
    authority_changing=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    request_model=VendorAppRequest,
    response_model=VendorAppView,
)
async def put_vendor_app(
    item: str,
    connector: str,
    client_id: str,
    client_secret: str | None = None,
    token_endpoint_auth_method: ClientAuthMethod | None = None,
    issuer: str | None = None,
) -> dict[str, Any]:
    """Store the vendor app — the client the administrator registered at the vendor — of ``item``'s ``connector``.

    It belongs to one sign-in service: a declared sign-in's issuer, or one a discovered sign-in's
    server lists (``issuer``, else the one the stored vendor app names while the server still lists
    it). The secret goes only to the sealed client store and is sent to no other sign-in service.
    """
    require_connector_store()
    entry, sign_in = _vendor_app_connector(item, connector)
    chosen, advertised = await _chosen_issuer(entry, sign_in, issuer)
    method = _client_method(token_endpoint_auth_method, bool(client_secret), advertised)
    try:
        await client_store.active_client_store().put_manual(connector, chosen, client_id, client_secret, method)
    except ConnectorStoreNotConfiguredError as exc:
        raise NotSupportedError(str(exc), extra={"code": NOT_CONFIGURED_CODE}) from exc
    logger.info("connectors: vendor app of connector %s set for %s (%s)", connector, chosen, method)
    return await _view(connector, item)


@operation(
    summary="Read the vendor app of an installed item's connector",
    tags=["marketplace"],
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    response_model=VendorAppView,
)
async def get_vendor_app(item: str, connector: str) -> dict[str, Any]:
    """The vendor app of ``item``'s ``connector``: its client id, method and issuer, and whether a secret is set."""
    require_connector_store()
    _vendor_app_connector(item, connector)
    return await _view(connector, item)


@operation(
    summary="Remove the vendor app of an installed item's connector",
    tags=["marketplace"],
    destructive=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    response_model=VendorAppView,
)
async def delete_vendor_app(item: str, connector: str) -> dict[str, Any]:
    """Remove the vendor app of ``item``'s ``connector`` and nothing else; answers the vendor app removed.

    The connections already made stay their owners' records; a refresh that then needs it refuses.
    """
    require_connector_store()
    _vendor_app_connector(item, connector)
    removed = await _view(connector, item)
    await client_store.active_client_store().delete_manual(connector)
    logger.info("connectors: vendor app of connector %s removed", connector)
    return removed


@operation(
    summary="Discover the sign-in services of an installed item's connector",
    tags=["marketplace"],
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    response_model=VendorAppDiscoveryView,
)
async def discover_vendor_app(item: str, connector: str, origin: str | None = None) -> dict[str, Any]:
    """The sign-in services the connector lists, the redirect URI an app must allow, whether a client is set.

    A discovered sign-in's server is asked; a declared one answers its one issuer, no call made.
    Persists nothing.
    """
    require_connector_store()
    entry, sign_in = _vendor_app_connector(item, connector)
    vendor_app_set = await client_store.active_client_store().manual(connector) is not None
    if sign_in.issuer is not None:
        servers, automatic = [sign_in.issuer], False
    else:
        found = await discover_or_refuse(entry.connector.discovery_url)
        servers = list(found.authorization_servers)
        automatic = found.registration_endpoint is not None or document_client(found, origin)
    return VendorAppDiscoveryView(
        authorization_servers=servers,
        redirect_uri=redirect_uri_for(origin),
        client_set=vendor_app_set or automatic,
    ).model_dump(mode="json")
