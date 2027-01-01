"""What the MCP door advertises: the authorization servers MCP clients sign in at, and the door's public URLs.

The door is on only when BOTH hold: an active identity provider declares an authorization
server (``IdentityProvider.authorization_servers``) or runs one itself
(``IdentityProvider.authorization_server_metadata``), and ``TAI_PUBLIC_BASE_URL``
is set. :func:`advertised_authorization_servers` is the one definition of that switch: the
protected-resource documents, the 401 pointer and the request resource all ask it. The two
URL builders are the only places a public URL of the door is composed; nothing reads a
request's own host or scheme.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from urllib.parse import urlsplit

from tai42_contract.access_control.identity import AuthorizationServerMetadata, IdentityProvider
from tai42_contract.app import tai42_app
from tai42_contract.urls import is_loopback_host

from tai42_skeleton.access_control.errors import AccessControlStartError
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.settings.public_base_url import PUBLIC_BASE_URL_SETTING, public_base_url_settings

logger = logging.getLogger(__name__)

# The RFC 9728 well-known prefix of a protected resource's metadata document.
PROTECTED_RESOURCE_METADATA_PREFIX = "/.well-known/oauth-protected-resource"


def advertised_authorization_servers() -> tuple[str, ...]:
    """The authorization servers this deployment advertises to MCP clients, in order, without duplicates.

    The declarations of the active identity providers, then the deployment's own public
    address when one of them runs an authorization server itself. Empty when access control
    is off or ``TAI_PUBLIC_BASE_URL`` is unset.
    """
    servers: dict[str, None] = {}
    own_server = False
    for provider in _advertising_providers():
        servers.update(dict.fromkeys(provider.authorization_servers()))
        own_server = own_server or provider.authorization_server_metadata() is not None
    if own_server:
        servers[_public_base_url()] = None
    return tuple(servers)


def own_authorization_server() -> tuple[str, AuthorizationServerMetadata] | None:
    """The issuer and metadata of the authorization server the deployment itself runs, or ``None``.

    The issuer is the deployment's public address; the metadata is the answer of the first
    active identity provider that gives one. ``None`` when access control is off or
    ``TAI_PUBLIC_BASE_URL`` is unset.
    """
    for provider in _advertising_providers():
        metadata = provider.authorization_server_metadata()
        if metadata is not None:
            return _public_base_url(), metadata
    return None


def _advertising_providers() -> Iterator[IdentityProvider]:
    """The active identity providers in their configured order, read the way the token verifier reads them.

    None when access control is off or ``TAI_PUBLIC_BASE_URL`` is unset. A provider missing
    while a reload swaps the providers is passed over (the request beneath is answered with
    the retriable reload envelope); one missing outside a reload is a fault and raises.
    """
    settings = access_control_settings()
    if not settings.enable or public_base_url_settings().base_url is None:
        return
    for name in settings.resolved_auth_providers():
        provider = tai42_app.accounts.active_provider(name)
        if provider is None:
            if reload_gate.reloading:
                continue
            raise RuntimeError(f"identity provider {name!r} is not registered; no reload is in progress")
        yield provider


def mcp_resource_url(endpoint_path: str) -> str:
    """The public URL of the MCP endpoint at ``endpoint_path`` — the protected resource a client signs in for."""
    return f"{_public_base_url()}{endpoint_path}"


def mcp_metadata_url(endpoint_path: str) -> str:
    """The public URL of the protected-resource metadata document of the MCP endpoint at ``endpoint_path``."""
    return f"{_public_base_url()}{PROTECTED_RESOURCE_METADATA_PREFIX}{endpoint_path}"


def _public_base_url() -> str:
    base = public_base_url_settings().base_url
    if base is None:
        raise RuntimeError(f"{PUBLIC_BASE_URL_SETTING} is unset; the MCP door advertises no URL")
    return base


def validate_declared_authorization_servers(providers: Iterable[tuple[str, IdentityProvider]]) -> None:
    """Refuse an invalid declaration and warn about a declaring provider the door cannot advertise.

    Run once per build over the providers it just instantiated. Each declared value must be
    an absolute ``https`` URL (``http`` only on a loopback host) with no query, fragment or
    userinfo, else :class:`AccessControlStartError` naming the provider and the rule it breaks — a bad
    declaration fails the build, it is never dropped. A provider that declares a server while
    ``TAI_PUBLIC_BASE_URL`` is unset logs one WARNING per build.
    """
    declaring: list[str] = []
    for name, provider in providers:
        servers = tuple(provider.authorization_servers())
        for value in servers:
            reason = _invalid_issuer_reason(value)
            if reason is not None:
                raise AccessControlStartError(
                    f"identity provider {name!r} declares an authorization server that is not a valid issuer "
                    f"identifier: {reason}"
                )
        if servers:
            declaring.append(name)
    if declaring and public_base_url_settings().base_url is None:
        logger.warning(
            "identity provider(s) %s declare an authorization server; MCP client sign-in is not advertised "
            "until %s is set",
            ", ".join(repr(name) for name in declaring),
            PUBLIC_BASE_URL_SETTING,
        )


def _invalid_issuer_reason(value: object) -> str | None:
    if not isinstance(value, str):
        return "it is not a string"
    if "?" in value or "#" in value:
        return "it must carry no query and no fragment"
    parts = urlsplit(value)
    if "@" in parts.netloc:
        return "it must carry no userinfo"
    host = parts.hostname
    if not host:
        return "it must be an absolute URL with a host"
    if parts.scheme == "https" or (parts.scheme == "http" and is_loopback_host(host)):
        return None
    return "it must be https:// (http:// only on a loopback host)"
