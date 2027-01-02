"""The vendor app of a connector: the deployment's own registration at the vendor.

Four administrator-only operations, each taking the connector's id or name: the vendor app's set, read (never
the secret: ``secret_set``) and removal, and its discovery. One store, the sealed client store's manual
row, holds the vendor app of every connector whose ways include ``oauth``. Each refuses with the
named 501 ``connectors-not-configured`` while the connector store is not configured. The client
secret is never logged, never answered and never written to the manifest.
"""

from __future__ import annotations

import logging
from typing import Any

from tai42_contract.access_control import acting_principal
from tai42_contract.connectors.errors import ConnectorError, ConnectorOutOfReachError
from tai42_contract.connectors.models import AutomaticClient, VendorAppDiscoveryView, VendorAppRequest, VendorAppView
from tai42_contract.connectors.providers import OAuthSignIn
from tai42_contract.secrets import SecretText

from tai42_skeleton.connectors.oauth import authorization, client_document, discovery, redirect
from tai42_skeleton.connectors.oauth.client import ClientAuthMethod
from tai42_skeleton.connectors.oauth.discovery import OAuthDiscoveryError, ProtectedResource
from tai42_skeleton.connectors.providers.registry import (
    ConnectorEntry,
    CustomSource,
    get_connector,
    written_connector,
)
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.connectors.store.client_store import StoredClient
from tai42_skeleton.operations.connector_discovery import discover_or_refuse, resource_or_refuse
from tai42_skeleton.operations.connector_store_gate import connector_store_refusals, require_connector_store
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError

logger = logging.getLogger(__name__)

# The code a vendor-app refusal carries when no sign-in service was chosen for the credentials;
# ``extra`` names the ones the server lists.
_ISSUER_REQUIRED_CODE = "connector-client-issuer-required"

_SECRET_METHODS: tuple[ClientAuthMethod, ...] = ("client_secret_post", "client_secret_basic")


async def _vendor_app_connector(connector_id: str) -> tuple[ConnectorEntry, OAuthSignIn]:
    """The installed connector ``connector_id``, an id or a name, and its sign-in; ``404`` / ``400`` otherwise."""
    try:
        entry = get_connector(await written_connector(connector_id, acting_principal()))
    except KeyError as exc:
        raise NotFoundError(str(ConnectorOutOfReachError(connector_id))) from exc
    if isinstance(entry.source, CustomSource):
        raise BadRequestError("the client of a custom connector is its maker's: edit the connector")
    try:
        return entry, authorization.sign_in_of(entry.descriptor)
    except authorization.NoOAuthWayError as exc:
        raise BadRequestError(str(exc)) from exc


def client_method(
    requested: ClientAuthMethod | None, has_secret: bool, advertised: tuple[str, ...] | None
) -> ClientAuthMethod:
    """The token-endpoint authentication method a connector's client is stored with.

    The requested one, else the first of ``client_secret_post`` / ``client_secret_basic`` the server
    lists when there is a secret (``client_secret_post`` when it lists none), else ``none``. Refused
    under ``client_secret`` when it does not fit the secret, and under ``token_endpoint_auth_method``
    when the server lists methods and not this one.
    """
    method: ClientAuthMethod
    if requested is not None:
        if (requested == "none") == has_secret:
            raise BadRequestError(
                "none takes no client secret" if has_secret else f"{requested} needs a client secret",
                extra={"field": "client_secret"},
            )
        method = requested
    elif has_secret:
        listed: list[ClientAuthMethod] = [m for m in _SECRET_METHODS if advertised and m in advertised]
        method = listed[0] if listed else "client_secret_post"
    else:
        method = "none"
    if advertised and method not in advertised:
        raise BadRequestError(
            f"the sign-in service does not accept the authentication method {method!r}; "
            f"it lists: {', '.join(advertised)}",
            extra={"field": "token_endpoint_auth_method"},
        )
    return method


async def _chosen_issuer(
    entry: ConnectorEntry, sign_in: OAuthSignIn, requested: str | None
) -> tuple[str, tuple[str, ...] | None]:
    """The sign-in service the vendor app belongs to, and the authentication methods it lists.

    A declared sign-in's one issuer (``requested`` must name it); a discovered sign-in's server lists
    them: ``requested`` names one, else the vendor app already stored names one it still lists; with
    neither, a ``400`` ``connector-client-issuer-required`` naming the listed ones. Of the listed
    ones the chosen one alone is asked for its metadata.
    """
    if sign_in.issuer is not None:
        if requested is not None and not discovery.same_issuer(requested, sign_in.issuer):
            raise BadRequestError(
                f"the server does not list the sign-in service {requested!r}; it lists: {sign_in.issuer}",
                extra={"issuers": [sign_in.issuer]},
            )
        return sign_in.issuer, None
    url = entry.descriptor.discovery_url
    resource = await resource_or_refuse(url)
    listed = list(resource.authorization_servers)
    if requested is not None:
        chosen = resource.listed_server(requested)
        if chosen is None:
            raise BadRequestError(
                f"the server does not list the sign-in service {requested!r}; it lists: {', '.join(listed)}",
                extra={"issuers": listed},
            )
    else:
        stored_issuer = await client_store.active_client_store().manual_issuer(entry.descriptor.id)
        chosen = None if stored_issuer is None else resource.listed_server(stored_issuer)
        if chosen is None:
            raise BadRequestError(
                "choose the sign-in service these credentials belong to; the server lists: " + ", ".join(listed),
                extra={"code": _ISSUER_REQUIRED_CODE, "issuers": listed},
            )
    found = await discover_or_refuse(url, bound_issuer=chosen, resource=resource)
    return chosen, found.token_endpoint_auth_methods_supported


async def _automatic_client(url: str, resource: ProtectedResource) -> AutomaticClient:
    """The client a sign-in with no vendor app gets at the first service ``resource`` lists, the one it goes to.

    A first service no sign-in can use gives none; the others stay the administrator's to choose.
    """
    try:
        found = await discovery.discover(url, fresh=True, resource=resource)
    except OAuthDiscoveryError as exc:
        logger.warning("connectors: the first sign-in service listed by %s cannot be used: %s", url, exc)
        return "none"
    return client_document.automatic_client(
        registration_published=found.registration_endpoint is not None,
        client_document_accepted=found.client_id_document_supported,
    )


def _no_vendor_app(connector_id: str) -> NotFoundError:
    return NotFoundError(f"connector {connector_id} has no vendor app")


def _view(stored: StoredClient) -> dict[str, Any]:
    return VendorAppView(
        client_id=stored.client_id,
        token_endpoint_auth_method=stored.auth_method,
        issuer=stored.issuer,
        secret_set=stored.client_secret is not None,
    ).model_dump(mode="json")


@operation(
    summary="Set the vendor app of a connector",
    tags=["connectors"],
    authority_changing=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    request_model=VendorAppRequest,
    response_model=VendorAppView,
)
async def put_vendor_app(
    connector_id: str,
    client_id: str,
    client_secret: SecretText | None = None,
    token_endpoint_auth_method: ClientAuthMethod | None = None,
    issuer: str | None = None,
) -> dict[str, Any]:
    """Store the vendor app — the client the administrator registered at the vendor — of ``connector_id``.

    It belongs to one sign-in service: a declared sign-in's issuer, or one a discovered sign-in's
    server lists (``issuer``, else the one the stored vendor app names while the server still lists
    it). The secret goes only to the sealed client store and is sent to no other sign-in service.
    """
    require_connector_store()
    entry, sign_in = await _vendor_app_connector(connector_id)
    connector_id = entry.descriptor.id
    chosen, advertised = await _chosen_issuer(entry, sign_in, issuer)
    method = client_method(token_endpoint_auth_method, bool(client_secret), advertised)
    with connector_store_refusals():
        stored = await client_store.active_client_store().put_manual(
            connector_id, chosen, client_id, client_secret, method
        )
    logger.info("connectors: vendor app of connector %s set for %s (%s)", connector_id, chosen, method)
    return _view(stored)


@operation(
    summary="Read the vendor app of a connector",
    tags=["connectors"],
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    response_model=VendorAppView,
)
async def get_vendor_app(connector_id: str) -> dict[str, Any]:
    """The vendor app of ``connector_id``: its client id, method and issuer, and whether a secret is set."""
    require_connector_store()
    entry, _sign_in = await _vendor_app_connector(connector_id)
    connector_id = entry.descriptor.id
    with connector_store_refusals():
        stored = await client_store.active_client_store().manual(connector_id)
    if stored is None:
        raise _no_vendor_app(connector_id)
    return _view(stored)


@operation(
    summary="Remove the vendor app of a connector",
    tags=["connectors"],
    destructive=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    response_model=VendorAppView,
)
async def delete_vendor_app(connector_id: str) -> dict[str, Any]:
    """Remove the vendor app of ``connector_id`` and nothing else; answers the vendor app removed.

    The connections already made stay their owners' records; a refresh that then needs it refuses.
    Of a vendor app no key opens the answer leaves the sealed facts, its method and ``secret_set``, null.
    """
    require_connector_store()
    entry, _sign_in = await _vendor_app_connector(connector_id)
    connector_id = entry.descriptor.id
    with connector_store_refusals():
        removed = await client_store.active_client_store().delete_manual(connector_id)
    if removed is None:
        raise _no_vendor_app(connector_id)
    logger.info("connectors: vendor app of connector %s removed", connector_id)
    try:
        return _view(client_store.open_row(removed))
    except (ConnectorError, ValueError) as exc:
        logger.warning("connectors: the vendor app removed of connector %s could not be opened: %s", connector_id, exc)
        return VendorAppView(
            client_id=removed.client_id, token_endpoint_auth_method=None, issuer=removed.issuer, secret_set=None
        ).model_dump(mode="json")


@operation(
    summary="Discover the sign-in services of a connector",
    tags=["connectors"],
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    response_model=VendorAppDiscoveryView,
)
async def discover_vendor_app(connector_id: str) -> dict[str, Any]:
    """The sign-in services the connector lists, the redirect URIs an app must allow, and its client.

    The client is whether a vendor app is set, and the one a sign-in gets without it. A discovered
    sign-in's server is asked; a declared one answers its one issuer, no call made. Persists nothing.
    """
    require_connector_store()
    entry, sign_in = await _vendor_app_connector(connector_id)
    connector_id = entry.descriptor.id
    if sign_in.issuer is not None:
        servers = [sign_in.issuer]
        automatic = client_document.automatic_client(registration_published=False, client_document_accepted=False)
    else:
        url = entry.descriptor.discovery_url
        resource = await resource_or_refuse(url)
        servers = list(resource.authorization_servers)
        automatic = await _automatic_client(url, resource)
    return VendorAppDiscoveryView(
        authorization_servers=servers,
        redirect_uris=redirect.callback_uris(),
        client_set=await client_store.active_client_store().manual_issuer(connector_id) is not None,
        automatic_client=automatic,
    ).model_dump(mode="json")
