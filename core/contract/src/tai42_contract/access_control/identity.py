"""Identity contract: resolve a caller's token into an authenticated identity."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import Any, NamedTuple, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict


class AuthIdentity(NamedTuple):
    """An authenticated caller: their ``user_id`` and the claims on their record."""

    user_id: str
    claims: dict[str, Any]


class ReadinessTarget(NamedTuple):
    """A backing store core's readiness probe should ping on a provider's behalf.

    ``name`` is the readiness-check label the probe reports under; ``client`` is
    the kit client CLASS that opens the connection; ``settings`` is that client's
    connection settings. Core enumerates the active provider's targets, dedupes
    them against every other subsystem's connections by identity, and pings each
    once under the readiness budget — so an identity store shared with another
    subsystem is pinged once and both report that one result.

    ``client`` and ``settings`` are typed loosely (``type`` / ``Any``): the
    contract layer does not depend on tai42-kit, so it cannot name kit's client or
    connection-settings classes. A provider fills them with the concrete kit types.
    """

    name: str
    client: type
    settings: Any


class AuthorizationServerMetadata(BaseModel):
    """What an OAuth client reads about the authorization server a provider itself runs at the deployment's address.

    The fields are those of RFC 8414 under its names; ``authorization_endpoint`` and
    ``token_endpoint`` are absolute URLs. ``client_id_metadata_document_supported`` says that a
    ``client_id`` may be the URL of the client's own metadata document. The ``issuer`` is not
    here: it is the deployment's public address, which the application adds.
    """

    model_config = ConfigDict(extra="forbid")

    authorization_endpoint: str
    token_endpoint: str
    response_types_supported: list[str]
    grant_types_supported: list[str]
    code_challenge_methods_supported: list[str]
    token_endpoint_auth_methods_supported: list[str]
    client_id_metadata_document_supported: bool


OWNER_USER_ID_CLAIM = "owner_user_id"
"""Identity-record claim naming the account that owns an API key.

Written by every ``ApiKeyIdentityProvider.provision`` implementation and read
by the application's per-request attenuation. Every api key belongs to a
principal, so every api-key identity record carries this claim; a record
without it is an invariant breach the application surfaces loudly at read.

Authoritative ONLY from the mint path (``ApiKeyIdentityProvider.provision``).
The application's verifier ENFORCES this: it strips this claim from the
resolved claims of any provider that is not an ``ApiKeyIdentityProvider``, so
owner attenuation can never be driven by an external issuer's claims. Provider
implementations SHOULD NOT emit this claim; a non-mintable provider that copies
external claims into the identity it returns MAY strip it itself as
defense-in-depth, but the enforced guarantee is the verifier's central strip.
"""


KEY_FINGERPRINT_CLAIM = "key_fingerprint"
"""``policy_data`` claim holding a key's per-mint identity (fresh ``uuid4`` hex per mint).

Bindings resolve against this, not the reusable ``user_id``, so a revoke+remint of the
same ``user_id`` fails closed. Authorization anchor, never a display field.
"""


DISABLED_CLAIM = "disabled"
"""``policy_data`` claim projecting a principal's ``disabled`` state onto its own policy row.

``True`` while the principal is disabled, absent otherwise. The principal record's
``disabled`` field is the authority; this claim is its enforcement projection, so the
per-request policy read denies a disabled principal (and every key it owns) without a
second lookup. Written only by the application's disabled writer, in the same transaction
as the principal record — never by a key mint, which refuses it, nor by a policy edit or a
rollback, which carry the stored value forward. Authorization anchor, never policy content.
"""


class IdentityProvider(ABC):
    """Validates an opaque token and returns the caller's identity."""

    @abstractmethod
    async def validate_token(self, token: str) -> AuthIdentity | None:
        """Return the :class:`AuthIdentity` for a valid token, or ``None`` if invalid.

        ``None`` means the provider does not accept the token: it is not this
        provider's kind of token, or it was judged and refused (expired, a bad
        signature, unknown). The next provider is asked; when none accepts the
        token, the caller is answered that its credential is invalid.

        A raise means the token could not be judged, because something the provider
        needs, such as its storage or an issuer's keys, failed. No further provider
        is asked, and the caller is answered that the check is unavailable. Never
        raise for a token that was judged, and never return ``None`` for one that
        was not. A refusal's reason belongs in the provider's log, without the token.
        """
        ...

    async def healthcheck(self) -> None:
        """Probe the provider's OWN storage; raise loudly on failure.

        Default no-op — a provider whose storage needs no boot probe inherits it.
        The skeleton awaits this at startup when access control is enabled, for
        WHATEVER provider is active (an OIDC/SAML provider that implements only this
        base class is boot-probed too), so a provider whose own backend is unusable
        fails the boot instead of the first authenticated request.
        """
        return

    def readiness_targets(self) -> Sequence[ReadinessTarget]:
        """Declare the backing store(s) core's ``/ready`` probe should ping for this provider.

        This is the mechanism by which core health-checks the active identity
        provider WITHOUT naming a concrete provider.

        Each :class:`ReadinessTarget` carries a check label plus the kit client class
        and connection settings core opens and pings, deduped against every other
        subsystem's connections so a shared store is pinged once. Returning a target
        is behaviourally identical to core having wired that connection itself.

        Default: no targets — a provider with no pingable backing store (e.g. one
        that validates tokens against an external IdP over HTTP) inherits the empty
        tuple, exactly as it inherits the ``healthcheck`` no-op. A provider backed by
        its own store overrides this to declare that store.
        """
        return ()

    def authorization_servers(self) -> Sequence[str]:
        """Issuer identifiers of the OAuth authorization servers whose access tokens this provider validates.

        Synchronous, cheap and free of I/O: it is read on refused requests. Each value is the
        issuer identifier a client should sign in at — an absolute ``https`` URL (``http`` only
        on a loopback host) with no query, fragment or userinfo; the application refuses an
        invalid value loudly when it builds the provider. The application publishes these
        values to MCP clients and names no concrete provider.

        A provider that declares a server is expected to accept a token only when its audience
        is the protected resource the request addresses (:func:`get_request_resource
        <tai42_contract.access_control.context.get_request_resource>`) — the audience rule of
        the MCP authorization specification, which only the provider can check because only it
        reads the token's claims.

        Default: none — the provider validates no OAuth issuer's tokens.
        """
        return ()

    def authorization_server_metadata(self) -> AuthorizationServerMetadata | None:
        """The metadata of the authorization server this provider itself runs at the deployment's address.

        Synchronous, cheap and free of I/O: it is read on refused requests. The application
        publishes the answer of the first active provider that gives one, with the deployment's
        public address as its ``issuer``, and advertises that address to MCP clients after the
        servers the providers declare.

        Default: ``None`` — the provider runs no authorization server.
        """
        return None


class ApiKeyIdentityProvider(IdentityProvider):
    """Provisioning interface for key-MINTING identity providers.

    Implemented only by providers that mint API keys (an OIDC/SAML provider does
    not mint and implements the plain :class:`IdentityProvider`). The api-key
    identity record — key hash -> ``{user_id, owner_user_id, description}`` plus the
    reverse user -> hash lookup — is OWNED by the provider's storage. Every method here
    works on the provider's OWN storage; none touches the skeleton's stores.
    """

    @abstractmethod
    async def provision(self, user_id: str, description: str, *, owner_user_id: str) -> str:
        """Write the key->identity record in the provider's OWN storage and return the RAW key.

        The identity record — key hash -> ``{user_id, owner_user_id, description}``
        plus the reverse user -> hash lookup — is owned by the provider. Async
        because provider storage (e.g. Redis) is reached over an async client.

        MUST reject a duplicate ``user_id`` — one that already has an identity
        record — by raising ``ValueError`` ATOMICALLY against its own storage,
        never by overwriting or appending. Per-user uniqueness of the record is the
        provider's to guarantee: two concurrent provisions of the same ``user_id``
        must not both write a record (which would strand one identity document
        unreachable through the reverse lookup, hence unrevocable). The
        orchestrating layer relies on this atomic guard, so a cross-backend
        pre-check is not a substitute.

        ``owner_user_id`` is REQUIRED: every api key belongs to a principal, so the
        implementation MUST persist it on the identity record under
        :data:`OWNER_USER_ID_CLAIM` so it surfaces in ``AuthIdentity.claims`` on
        every subsequent ``validate_token``. A ``None`` or empty owner is a
        ``ValueError`` raised BEFORE any write.
        """
        ...

    @abstractmethod
    async def revoke(self, user_id: str) -> bool:
        """Delete the identity record so the key stops authenticating immediately.

        Return ``False`` if the user is unknown.
        """
        ...

    @abstractmethod
    async def update_description(self, user_id: str, description: str) -> bool:
        """Rewrite the ``description`` field of the stored identity record — its single home.

        Return ``False``, with nothing written, if the user has no identity record. Finding the
        record and writing it MUST be one atomic step against the provider's own storage: a
        record deleted meanwhile answers ``False``, and a description never creates a record.
        Repeating the call with the same description is harmless.
        """
        ...

    @abstractmethod
    async def has_identity(self, user_id: str) -> bool:
        """Whether ``user_id`` has an identity record; nothing is changed.

        Reads that user's record alone, never the whole store. A fault raises: an existence
        that could not be read is never answered.
        """
        ...

    @abstractmethod
    async def list_identities(self) -> list[tuple[str, str]]:
        """Enumerate every stored identity as ``(user_id, description)``."""
        ...


@runtime_checkable
class IdentityProviderSettings(Protocol):
    """Marker for the settings object an identity-provider factory receives.

    A provider factory is ``Callable[[IdentityProviderSettings], IdentityProvider]``.
    The application injects its own settings object here; the factory contract stays
    in the contract layer without the contract naming an application class.

    The contract names no backing-store field on this Protocol: a provider reads its
    OWN configuration — connection handles, key namespaces — from its own settings,
    never off this object. That is what lets any identity provider (one backed by
    Redis, one that validates against an external issuer over HTTP) be constructed
    through this one seam without the contract assuming a particular store.
    """


__all__ = [
    "KEY_FINGERPRINT_CLAIM",
    "OWNER_USER_ID_CLAIM",
    "ApiKeyIdentityProvider",
    "AuthIdentity",
    "AuthorizationServerMetadata",
    "IdentityProvider",
    "IdentityProviderSettings",
    "ReadinessTarget",
]
