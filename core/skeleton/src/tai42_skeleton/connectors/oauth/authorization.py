"""The one resolved-authorization seam every OAuth door of the connectors engine uses.

The four doors — the authorize URL, the code exchange, the refresh and the revoke — never read the
connector's sign-in themselves: they ask :func:`resolve_authorization` for the endpoints (from the
sign-in for a declared one, from :func:`discover` for a discovered one) and :func:`resolve_client`
for the client — the connector's vendor app, a client this deployment registered, or its
client-identity document; the recipe names no client. A caller already bound to an issuer (a
login's, a grant's) asks for that issuer.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from tai42_contract.connectors.errors import ConnectorClientRequiredError
from tai42_contract.connectors.models import ConnectionGrant, ConnectionRecord
from tai42_contract.connectors.providers import ConnectorDescriptor, OAuthSignIn
from tai42_contract.errors import ErrorKind

from tai42_skeleton.connectors.oauth import client_document, registration
from tai42_skeleton.connectors.oauth.client import ClientAuthMethod, OAuthError
from tai42_skeleton.connectors.oauth.discovery import OAuthDiscoveryError, discover, same_issuer
from tai42_skeleton.connectors.store import client_store

ClientSource = Literal["manual", "document", "dynamic"]

OFFLINE_ACCESS = "offline_access"


@dataclass(frozen=True)
class ResolvedAuthorization:
    """The endpoints and facts one OAuth door needs, for a declared or a discovered sign-in.

    ``guarded`` marks a discovered sign-in: every request to these endpoints goes through the URL
    guard. A declared sign-in carries its declared issuer, no resource, no scopes from discovery
    and both capability flags ``False``.
    """

    authorization_endpoint: str
    token_endpoint: str
    revocation_endpoint: str | None
    registration_endpoint: str | None
    issuer: str
    resource: str | None
    challenge_scopes: tuple[str, ...] | None
    scopes_supported: tuple[str, ...]
    offline_access_supported: bool
    token_endpoint_auth_methods_supported: tuple[str, ...] | None
    client_id_document_supported: bool
    iss_parameter_supported: bool
    guarded: bool


@dataclass(frozen=True)
class ResolvedClient:
    """The OAuth client a door authenticates as.

    Its id, its secret (``None`` for a public client) and how it sends them.
    """

    client_id: str
    client_secret: str | None = field(repr=False)
    auth_method: ClientAuthMethod
    source: ClientSource
    # The client-store row of a manual or dynamic client; ``None`` for a document client.
    client_row_id: str | None = None


class OAuthIssuerMismatchError(OAuthError):
    """The login redirect's ``iss`` is not the issuer the login was started with, or is missing where required."""

    __tai_error_kind__ = ErrorKind.UNAUTHORIZED


class OAuthAuthorizationCancelledError(OAuthError):
    """The authorization server answered the login redirect with an ``error`` (the user cancelled or denied)."""

    __tai_error_kind__ = ErrorKind.CANCELLED


class GrantUnservableError(Exception):
    """A stored grant can no longer be refreshed or revoked under its connector's current sign-in.

    The grant belongs to another authorization server than the sign-in names; nothing carrying a
    secret or a token was sent. A refresh takes the terminal transition.
    """


@dataclass(frozen=True)
class GrantAuthorization:
    """How a stored grant is refreshed or revoked: the resolved endpoints, its client and its ``resource``."""

    resolved: ResolvedAuthorization
    # The client the grant was issued to.
    client_id: str | None
    resource: str | None


# -- endpoints -----------------------------------------------------------------------------------


def _sign_in(descriptor: ConnectorDescriptor) -> OAuthSignIn:
    sign_in = descriptor.sign_in
    if sign_in is None:
        raise RuntimeError(f"connector {descriptor.id!r} has no oauth way: it has no authorization")
    return sign_in


def _declared(descriptor: ConnectorDescriptor) -> ResolvedAuthorization:
    sign_in = _sign_in(descriptor)
    endpoints, issuer = sign_in.endpoints, sign_in.issuer
    if endpoints is None or issuer is None:
        raise RuntimeError(f"connector {descriptor.id!r} has a discovered sign-in, not a declared one")
    return ResolvedAuthorization(
        authorization_endpoint=endpoints.authorize,
        token_endpoint=endpoints.token,
        revocation_endpoint=endpoints.revoke,
        registration_endpoint=None,
        issuer=issuer,
        resource=None,
        challenge_scopes=None,
        scopes_supported=(),
        offline_access_supported=False,
        token_endpoint_auth_methods_supported=None,
        client_id_document_supported=False,
        iss_parameter_supported=False,
        guarded=False,
    )


async def resolve_authorization(
    descriptor: ConnectorDescriptor, *, bound_issuer: str | None = None, fresh: bool = False
) -> ResolvedAuthorization:
    """Resolve the endpoints and facts of ``descriptor``'s sign-in for one door.

    Declared: from the sign-in's endpoints and issuer. Discovered: from :func:`discover` of the
    connector's MCP URL, bound to the caller's ``bound_issuer``; a bound issuer the server does not
    list raises ``OAuthDiscoveryError(step="issuer-mismatch")``. A connector with no oauth way
    raises ``RuntimeError`` (a caller bug).
    """
    if not _sign_in(descriptor).is_discovered:
        return _declared(descriptor)
    found = await discover(descriptor.discovery_url, fresh=fresh, bound_issuer=bound_issuer)
    return ResolvedAuthorization(
        authorization_endpoint=found.authorization_endpoint,
        token_endpoint=found.token_endpoint,
        revocation_endpoint=found.revocation_endpoint,
        registration_endpoint=found.registration_endpoint,
        issuer=found.issuer,
        resource=found.resource,
        challenge_scopes=found.challenge_scopes,
        scopes_supported=found.scopes_supported,
        offline_access_supported=found.offline_access_supported,
        token_endpoint_auth_methods_supported=found.token_endpoint_auth_methods_supported,
        client_id_document_supported=found.client_id_document_supported,
        iss_parameter_supported=found.iss_parameter_supported,
        guarded=True,
    )


# -- clients -------------------------------------------------------------------------------------


async def resolve_client(
    descriptor: ConnectorDescriptor,
    resolved: ResolvedAuthorization,
    *,
    redirect_uri: str | None = None,
    client_id: str | None = None,
    origin: str | None = None,
) -> ResolvedClient:
    """Resolve the client a door authenticates as.

    * ``client_id`` given (a grant's client, or the client a login started with): this
      deployment's client-identity document when ``client_id`` is its URL, else the stored client
      of that id at ``resolved.issuer``; a missing or dead row raises.
    * ``redirect_uri`` given (a new flow from deployment ``origin``), the first that applies: the
      connector's vendor app for the issuer; the client-identity document, when the server
      supports it and ``origin`` is a document origin; a usable dynamic client registered for
      ``redirect_uri``; a client registered now at the server's registration endpoint.
    * neither, or none of these: :class:`ConnectorClientRequiredError`.
    """
    issuer = resolved.issuer
    if client_id is not None:
        return await _client_of_grant(descriptor, issuer, client_id)
    if redirect_uri is not None:
        return await _client_for_flow(descriptor, resolved, issuer, redirect_uri, origin)
    raise ConnectorClientRequiredError(descriptor.id, "the record holds no grant to resolve a stored client from")


def _document_client(client_id: str) -> ResolvedClient:
    return ResolvedClient(client_id=client_id, client_secret=None, auth_method="none", source="document")


def _stored(found: client_store.StoredClient) -> ResolvedClient:
    return ResolvedClient(
        client_id=found.client_id,
        client_secret=found.client_secret,
        auth_method=found.auth_method,
        source=found.source,
        client_row_id=found.client_row_id,
    )


async def _client_of_grant(descriptor: ConnectorDescriptor, issuer: str, client_id: str) -> ResolvedClient:
    if client_document.is_own_client_document(client_id):
        return _document_client(client_id)
    found = await client_store.active_client_store().get(descriptor.id, issuer, client_id)
    if found is None:
        raise ConnectorClientRequiredError(descriptor.id, f"the client {client_id!r} of {issuer!r} is no longer stored")
    if found.dead:
        raise ConnectorClientRequiredError(
            descriptor.id, f"the authorization server {issuer!r} refused the client {client_id!r}"
        )
    return _stored(found)


async def _client_for_flow(
    descriptor: ConnectorDescriptor,
    resolved: ResolvedAuthorization,
    issuer: str,
    redirect_uri: str,
    origin: str | None,
) -> ResolvedClient:
    store = client_store.active_client_store()
    found = await store.find_for_flow(descriptor.id, issuer, redirect_uri)
    if found is not None and found.source == "manual":
        return _stored(found)
    if resolved.client_id_document_supported and origin is not None and client_document.eligible(origin):
        return _document_client(client_document.client_document_url(origin))
    if found is not None:
        return _stored(found)
    if resolved.registration_endpoint is None:
        raise ConnectorClientRequiredError(
            descriptor.id, f"the authorization server {issuer!r} offers no registration and no client is set"
        )
    scopes = requested_scopes(descriptor, descriptor.sub_services, resolved)
    registered = await registration.register_client(descriptor, resolved, redirect_uri, scopes=scopes)
    return _stored(await store.add_dynamic(descriptor.id, issuer, registered))


# -- grants --------------------------------------------------------------------------------------


async def resolve_for_grant(descriptor: ConnectorDescriptor, grant: ConnectionGrant | None) -> GrantAuthorization:
    """Resolve how a stored grant is refreshed or revoked under ``descriptor``'s sign-in as it is now.

    Raises :class:`GrantUnservableError` when the grant belongs to another authorization server than
    the sign-in names (a declared issuer the grant was not issued by; a server that no longer lists
    the grant's issuer). ``OAuthDiscoveryError`` otherwise propagates: the grant may still recover.
    """
    if not _sign_in(descriptor).is_discovered:
        declared = _declared(descriptor)
        if grant is not None and not same_issuer(grant.issuer, declared.issuer):
            raise GrantUnservableError(
                f"connector {descriptor.id!r} declares the issuer {declared.issuer!r}; the grant was issued by "
                f"{grant.issuer!r}"
            )
        return GrantAuthorization(
            resolved=declared, client_id=None if grant is None else grant.client_id, resource=None
        )
    bound = grant.issuer if grant is not None else None
    try:
        resolved = await resolve_authorization(descriptor, bound_issuer=bound)
    except OAuthDiscoveryError as exc:
        if exc.step == "issuer-mismatch" and grant is not None:
            raise GrantUnservableError(
                f"the server of connector {descriptor.id!r} no longer lists the grant's issuer {grant.issuer!r}"
            ) from exc
        raise
    if grant is None:
        return GrantAuthorization(resolved=resolved, client_id=None, resource=None)
    return GrantAuthorization(resolved=resolved, client_id=grant.client_id, resource=grant.resource)


def grant_for(resolved: ResolvedAuthorization, client: ResolvedClient) -> ConnectionGrant:
    """The grant a new login records: the issuer and the resource it was made at, and its client."""
    return ConnectionGrant(issuer=resolved.issuer, resource=resolved.resource, client_id=client.client_id)


# -- scopes --------------------------------------------------------------------------------------


def _unique(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def requested_scopes(
    descriptor: ConnectorDescriptor,
    sub_services: Iterable[str],
    resolved: ResolvedAuthorization,
    *,
    record: ConnectionRecord | None = None,
) -> list[str]:
    """The scopes a login asks for.

    The descriptor's scopes for the enabled sub-services when there are any (sent unchanged); else
    the scopes the server's challenge named; else the protected-resource document's
    ``scopes_supported``; else none. In the two discovered cases ``offline_access`` is added when the
    authorization server lists it. A reconnect or toggle (``record``) asks for the union of that
    list, the record's granted scopes and the scopes it is known to lack, order kept.
    """
    declared = sorted({scope for sub_id in sub_services for scope in descriptor.sub_services[sub_id].scopes})
    if declared:
        scopes = declared
    else:
        discovered = list(resolved.challenge_scopes or resolved.scopes_supported)
        if discovered and resolved.offline_access_supported and OFFLINE_ACCESS not in discovered:
            discovered.append(OFFLINE_ACCESS)
        scopes = discovered
    if record is None:
        return scopes
    return _unique([*scopes, *record.granted_scopes, *record.scopes_wanted])


# -- the issuer check on the login redirect -------------------------------------------------------


def check_redirect_issuer(*, recorded_issuer: str, iss_required: bool, iss: str | None) -> None:
    """Apply the authorization-response issuer check (RFC 9207) before the redirect is acted on.

    A present ``iss`` must equal the recorded issuer exactly, and an absent one is refused when the
    metadata said the server sends it. Raises :class:`OAuthIssuerMismatchError`.
    """
    if iss is None:
        if iss_required:
            raise OAuthIssuerMismatchError("the authorization response carries no iss although the server sends one")
        return
    if not same_issuer(iss, recorded_issuer):
        raise OAuthIssuerMismatchError("the authorization response's iss is not the issuer this login was started with")
