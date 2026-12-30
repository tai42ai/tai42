"""Connection domain models + wire models.

- ``ConnectionFacts``: a connection's non-secret fields, which the token store keeps in columns.
- ``ConnectionRecord``: the whole connection, its facts and its secrets (tokens, field values),
  the secrets sealed in one AES-GCM blob beside the facts.
- ``ConnectorRef``: the back-reference on a managed manifest entry — the connector and the
  sub-service it serves. Credentials never live in the manifest; the platform resolves the
  acting principal's connection on each request.
- ``ResolvedConnection``: what the resolver hands an item at the moment of use.
- The ``*View`` / ``*Request`` / ``*Response`` models are the wire shape of
  ``/api/connections/*`` and of a connector's vendor-app routes (narrower than the
  persisted record — no tokens).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

from tai42_contract.connectors.errors import ConnectionSealMismatchError
from tai42_contract.connectors.providers import (
    MAX_SUB_SERVICES,
    SLUG_RE,
    CredentialKind,
)
from tai42_contract.ownership.kinds import SHARED_CONNECTION_KIND_KEY, KindNoun, OwnedKind, OwnershipLevel
from tai42_contract.ownership.record import OwnedRecord

# --- Shared identifier validators ---------------------------------------

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)


def normalize_uuid(value: str) -> str:
    """Return ``value`` lowercased, raising ``ValueError`` when it is not a canonical UUID string."""
    if not UUID_RE.match(value):
        raise ValueError(f"not a valid UUID: {value!r}")
    return value.lower()


def check_slug(value: str) -> str:
    """Return ``value`` unchanged when it is a valid slug, else raise ``ValueError``."""
    if not SLUG_RE.match(value):
        raise ValueError(f"must be lowercase, start with a letter, then alphanumeric or underscore: {value!r}")
    return value


# --- Persisted record ---------------------------------------------------

#: The owned kind of a connection: a personal thing, shared with the whole deployment or not at all.
CONNECTION_KIND = OwnedKind(
    level=OwnershipLevel.PERSONAL,
    key=SHARED_CONNECTION_KIND_KEY,
    feature="connections",
    noun=KindNoun(one="connection", many="connections"),
)

#: A connection's state: ``connected`` used; ``expired`` renewed at its next use where its grant can
#: be; ``revoked`` and ``error`` refused until its owner reconnects it.
ConnectionState = Literal["connected", "expired", "revoked", "error"]

#: The vendor's answer where the platform let go of a credential.
VendorRevocation = Literal["revoked", "skipped", "failed"]


class ConnectionGrant(BaseModel):
    """Where an OAuth grant of a discovered sign-in was obtained, so it is refreshed and revoked the same way.

    ``issuer`` is the authorization server that issued it, ``resource`` the protected-resource value
    the grant is bound to, ``client_id`` the client it was issued to. It holds no secret.
    """

    issuer: str
    resource: str | None = None
    client_id: str | None = None


class ConnectionFacts(OwnedRecord):
    """A connection's non-secret fields: what a store keeps readable beside the sealed secrets.

    ``owner`` is the connecting principal; ``visibility`` ``private`` or ``shared`` (with ``*``,
    the deployment's fallback for its connector); ``enabled`` is always ``true`` — a connection's
    end is its ``state``. ``way`` is the id of the way it was made under and ``kind`` that way's
    credential kind. ``connector_display_name`` is the connector's display name as the connection
    was last made. Validators run on load AND on attribute assignment, so malformed facts fail loud
    at the load/mutation site.
    """

    ownership_kind: ClassVar[OwnedKind] = CONNECTION_KIND
    model_config = ConfigDict(validate_assignment=True, extra="forbid")

    connection_id: str
    connector_id: str = Field(min_length=1, max_length=64)
    connector_display_name: str
    way: str
    kind: CredentialKind

    # The account's identity at the service; never an authorization basis: an id token's is read
    # WITHOUT signature verification. ``None`` where the service gives none.
    account_identity: str | None = None
    # Plaintext facts of the account, by key.
    details: dict[str, str] = Field(default_factory=dict)
    # The connection's own values over the installation's, in the shape its connector's plugin
    # registered; it holds no secret.
    settings: dict[str, Any] = Field(default_factory=dict)

    enabled_sub_services: list[str] = Field(default_factory=list, max_length=MAX_SUB_SERVICES)
    granted_scopes: list[str] = Field(default_factory=list)
    # OAuth only: scopes a server said the token lacks; the next reconnect asks for them too.
    scopes_wanted: list[str] = Field(default_factory=list)
    access_token_expires_at: datetime | None = None
    # OAuth only. ``None``: the grant was obtained under a declared sign-in (no ``resource``).
    grant: ConnectionGrant | None = None

    state: ConnectionState = "connected"
    # The state writer's sentence: required in ``error``, absent in ``connected``.
    state_text: str | None = None
    vendor_revocation: VendorRevocation | None = None

    # Whether the record holds the slot its ``visibility`` names on a ``one`` connector; ``None`` on a
    # ``many`` connector, whose records take no slot.
    single: bool | None

    created_at: datetime
    # The last connect or reconnect.
    credential_written_at: datetime

    @field_validator("connection_id")
    @classmethod
    def _check_connection_id(cls, value: str) -> str:
        return normalize_uuid(value)

    @field_validator("connector_id", "way")
    @classmethod
    def _check_slugs(cls, value: str) -> str:
        return check_slug(value)

    @field_validator("enabled_sub_services")
    @classmethod
    def _check_sub_services(cls, value: list[str]) -> list[str]:
        return [check_slug(item) for item in value]

    @field_validator("access_token_expires_at", "created_at", "credential_written_at")
    @classmethod
    def _ensure_tz_aware(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("datetime must be timezone-aware (UTC)")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def _check_state(self) -> Self:
        if not self.enabled:
            raise ValueError("a connection is never disabled: its end is its state")
        if self.state == "error" and self.state_text is None:
            raise ValueError("state_text is present where state is error")
        if self.state == "connected" and self.state_text is not None:
            raise ValueError("state_text is absent where state is connected")
        return self

    @model_validator(mode="after")
    def _check_kind(self) -> Self:
        if self.kind != "oauth" and (self.grant is not None or self.scopes_wanted):
            raise ValueError(f"{self.kind} connection must not carry a grant or scopes_wanted")
        if self.kind in ("form", "none") and self.access_token_expires_at is not None:
            raise ValueError(f"{self.kind} connection must not carry an expiry")
        return self

    @property
    def shared(self) -> bool:
        """Whether this is a shared connection of its connector."""
        return self.visibility == "shared"


class _SealedSecrets(BaseModel):
    """The sealed part of a connection: its secrets, and whose they are."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    connector_id: str
    owner: str
    visibility: Literal["private", "shared"]
    access_token: SecretStr | None
    refresh_token: SecretStr | None
    config_values: dict[str, SecretStr]


class ConnectionRecord(ConnectionFacts):
    """One connection whole: its facts and its secrets, encrypted and persisted by a ConnectorTokenStore.

    A ``revoked`` record holds no secret.
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    # SecretStr keeps the secrets out of repr/logs/tracebacks; to_sealed_json() is the only path that
    # exposes the plaintext (for the encrypt step).
    # An ``oauth`` grant's; an ``external`` credential's where it has one.
    access_token: SecretStr | None = None
    # OAuth only.
    refresh_token: SecretStr | None = None
    # The way's field values and an ``external`` credential's own fields, by key.
    config_values: dict[str, SecretStr] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_credential(self) -> Self:
        if self.state == "revoked":
            if self.access_token is not None or self.refresh_token is not None or self.config_values:
                raise ValueError("a revoked connection holds no token and no value")
            return self
        if self.kind == "oauth" and not self.access_token:
            raise ValueError("oauth connection requires an access token")
        if self.kind in ("form", "none") and self.access_token is not None:
            raise ValueError(f"{self.kind} connection must not carry tokens")
        if self.kind != "oauth" and self.refresh_token is not None:
            raise ValueError(f"{self.kind} connection must not carry a refresh token")
        if self.kind in ("oauth", "none") and self.config_values:
            raise ValueError(f"{self.kind} connection must not carry config_values")
        return self

    @property
    def holds_grant(self) -> bool:
        """Whether this is an ``oauth`` connection still holding its grant's tokens (a revoked one does not)."""
        return self.kind == "oauth" and self.access_token is not None

    def facts(self) -> ConnectionFacts:
        """The record without its secrets."""
        return ConnectionFacts(**{name: getattr(self, name) for name in ConnectionFacts.model_fields})

    def to_sealed_json(self) -> str:
        """The secrets in plaintext, with whose they are, for the encrypt step; every other serializer redacts them."""
        return json.dumps(
            {
                "connector_id": self.connector_id,
                "owner": self.owner,
                "visibility": self.visibility,
                "access_token": self.access_token.get_secret_value() if self.access_token else None,
                "refresh_token": self.refresh_token.get_secret_value() if self.refresh_token else None,
                "config_values": {key: value.get_secret_value() for key, value in self.config_values.items()},
            }
        )

    @classmethod
    def opened(cls, facts: ConnectionFacts, sealed_json: str | bytes | None) -> Self:
        """The record of ``facts`` and the secrets :meth:`to_sealed_json` wrote; ``None`` for an ended one's, emptied.

        The facts are plain text beside the sealed secrets, so facts that name another connector,
        owner or visibility than the secrets were sealed for, or that lost the secrets of a record
        not ``revoked``, raise :class:`ConnectionSealMismatchError`.
        """
        fields = {name: getattr(facts, name) for name in ConnectionFacts.model_fields}
        if sealed_json is None:
            if facts.state != "revoked":
                raise ConnectionSealMismatchError(facts.connection_id)
            return cls(**fields)
        sealed = _SealedSecrets.model_validate_json(sealed_json)
        if (sealed.connector_id, sealed.owner, sealed.visibility) != (
            facts.connector_id,
            facts.owner,
            facts.visibility,
        ):
            raise ConnectionSealMismatchError(facts.connection_id)
        return cls(
            **fields,
            access_token=sealed.access_token,
            refresh_token=sealed.refresh_token,
            config_values=sealed.config_values,
        )


class ConnectorRef(BaseModel):
    """Marker on a managed manifest entry: the connector whose connection it is served with, and its sub-service.

    ``sub_service`` is ``None`` on the entry of an ``mcp-server`` item that uses a connector another
    item ships (its own server, no sub-service). Hand-authored entries leave ``managed`` as ``None``.
    """

    # ``extra="forbid"``: an unknown key on a manifest entry's marker is a
    # misconfig — fail loudly naming the key rather than silently dropping it.
    model_config = ConfigDict(extra="forbid")

    connector_id: str = Field(min_length=1, max_length=64)
    sub_service: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("connector_id")
    @classmethod
    def _check_connector(cls, value: str) -> str:
        return check_slug(value)

    @field_validator("sub_service")
    @classmethod
    def _check_sub_service(cls, value: str | None) -> str | None:
        return None if value is None else check_slug(value)


# --- The resolver's result ----------------------------------------------


class ConnectionCredential(BaseModel):
    """The credential a resolved connection carries: its ``access_token``, its ``fields``, or neither.

    An ``oauth`` connection carries the token, a ``form`` one the fields, an ``external`` one what its
    page yielded beside the fields of its way, a ``none`` one nothing. Every value is a
    :class:`~pydantic.SecretStr`, kept out of repr/logs/tracebacks. ``fields`` is keyed by the way's
    field keys; where a value goes on a server is each field's ``target``.
    """

    access_token: SecretStr | None = None
    fields: dict[str, SecretStr] = Field(default_factory=dict)


class ResolvedConnection(BaseModel):
    """What the resolver hands at the moment of use; it lives no longer than the act that asked.

    ``id`` the connection, ``shared`` whether it is a shared one, ``expires_at`` its credential's
    expiry where it has one, and the ``credential`` the item receives; every other field is the
    record's non-secret fact of that name.
    """

    id: str
    connector_id: str
    connector_display_name: str
    way: str
    kind: CredentialKind
    owner: str
    shared: bool
    account_identity: str | None = None
    details: dict[str, str] = Field(default_factory=dict)
    settings: dict[str, Any] = Field(default_factory=dict)
    enabled_sub_services: list[str]
    granted_scopes: list[str] = Field(default_factory=list)
    scopes_wanted: list[str] = Field(default_factory=list)
    grant: ConnectionGrant | None = None
    state: ConnectionState = "connected"
    state_text: str | None = None
    vendor_revocation: VendorRevocation | None = None
    single: bool | None
    created_at: datetime
    credential_written_at: datetime
    expires_at: datetime | None = None
    credential: ConnectionCredential


@dataclass(frozen=True)
class ConnectionRefusal:
    """The resolver's refusal of a connection that stands; ``text`` is what the person reads."""

    text: str


# --- Wire models (/api/connections/*) ------------------------------------


class ConnectionView(BaseModel):
    """Wire view of one connection served by ``/api/connections/*``: its facts, and what they are to the caller."""

    connection_id: str
    connector_id: str
    connector_display_name: str
    way: str
    kind: CredentialKind
    owner: str
    owner_display_name: str
    visibility: Literal["private", "shared"]
    shared_with: Literal["*"] | None = None
    account_identity: str | None = None
    details: dict[str, str] = Field(default_factory=dict)
    # The connection's own values over the installation's; one it does not hold is the installation's.
    settings: dict[str, Any] = Field(default_factory=dict)
    state: ConnectionState
    state_text: str | None = None
    vendor_revocation: VendorRevocation | None = None
    # Why the caller may not use the connection's connector; null where they may.
    unavailable: str | None
    # Whether the record holds the slot its ``visibility`` names, as the store's slot index holds it:
    # ``false`` on a record written beside the one its owner holds; null on a ``many`` connector's.
    holds_slot: bool | None
    enabled_sub_services: list[str]
    granted_scopes: list[str]
    # Scopes a server said the token lacks; the next reconnect asks for them.
    scopes_wanted: list[str] = Field(default_factory=list)
    access_token_expires_at: datetime | None = None
    grant: ConnectionGrant | None = None
    # The non-secret field values by key, to the connection's owner alone; null to everyone else.
    values: dict[str, str] | None = None
    # Sub-services whose MCP server did not answer a live reachability probe. Populated only on
    # the single-connection GET (the list is probe-free, so it is always empty there).
    unreachable_sub_services: list[str] = Field(default_factory=list)
    created_at: datetime
    credential_written_at: datetime


class ConnectionsListResponse(BaseModel):
    """The caller's own connections and the shared ones, with the count not served."""

    items: list[ConnectionView]
    total: int
    # Count of the listed connections the resolver would not serve the caller (independent of any
    # ``state`` filter or ``limit``) — the badge count the UI shows.
    unhealthy: int


class StartConnectRequest(BaseModel):
    """``POST /api/connections/start``: the connector, the way, the way's fields, where the flow ends."""

    model_config = ConfigDict(extra="forbid")

    connector_id: str
    way: str
    fields: dict[str, str] = Field(default_factory=dict)
    # A same-origin path to land on after consent; omitted, the deployment's declared connections page.
    return_url: str | None = None
    # The session's connect ask the flow answers at its end.
    ask: str | None = None


class ReconnectRequest(BaseModel):
    """``POST /api/connections/{id}/reconnect``: the recorded way, or another of the connector's ways."""

    model_config = ConfigDict(extra="forbid")

    way: str | None = None
    fields: dict[str, str] = Field(default_factory=dict)
    return_url: str | None = None
    # The session's connect ask the flow answers at its end.
    ask: str | None = None


class ConfirmAskRequest(BaseModel):
    """``POST /api/connections/{id}/confirm-ask``: the connect ask the person says yes to."""

    model_config = ConfigDict(extra="forbid")

    ask: str


class ConnectAskOutcome(BaseModel):
    """What a connect flow says of the ask it named: its id, and why it is unanswered where it is.

    ``ask`` alone is set where the ask was answered; no field is, where the flow named none.
    """

    ask: str | None = None
    # A step's hold: the text the person reads; the connection made, the ask open.
    ask_held: str | None = None
    # A step's question: the text the person says yes to; the connection made, the ask open.
    ask_confirm: str | None = None
    # The answer door's text for an ask that ended since the flow's start; the connection made.
    ask_closed: str | None = None


class ConnectionFlowView(ConnectionView, ConnectAskOutcome):
    """A connect or reconnect that made its connection at once: the view, with what the flow says of its ask."""


class StartConnectResponse(BaseModel):
    """An ``oauth`` or ``external`` way's start: the caller opens ``authorize_url`` in a popup."""

    flow_id: str
    authorize_url: str


class PatchSubServicesRequest(BaseModel):
    """Request body to change a connection's enabled sub-services."""

    enabled_sub_services: list[str] = Field(min_length=1, max_length=MAX_SUB_SERVICES)
    # A same-origin path to land on after consent; omitted, the deployment's declared connections page.
    return_url: str | None = None


class PatchSubServicesResponse(BaseModel):
    """Wire response for a sub-service change, including any forked consent flow."""

    connection_id: str
    enabled_sub_services: list[str]
    consent_required: bool
    flow_id: str | None = None
    authorize_url: str | None = None


class ConnectionSettingsRequest(BaseModel):
    """``PUT /api/connections/{id}/settings``: the connection's own settings, in place of all it held."""

    model_config = ConfigDict(extra="forbid")

    settings: dict[str, Any]


class ConnectionSettingsResponse(BaseModel):
    """Wire response for a write of a connection's own settings: what is stored of them."""

    connection_id: str
    settings: dict[str, Any]


class DisconnectResponse(BaseModel):
    """Wire response for a disconnect: the vendor's answer, and the HTTP status it answered with where it did."""

    connection_id: str
    vendor_revocation: VendorRevocation
    vendor_status: int | None = None


# --- Wire models (a connector's vendor-app routes) -------


class VendorAppRequest(BaseModel):
    """``PUT …/vendor-app``: the client of the app the administrator registered at the vendor."""

    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(min_length=1)
    client_secret: SecretStr | None = None
    token_endpoint_auth_method: Literal["client_secret_post", "client_secret_basic", "none"] | None = None
    # The sign-in service the credentials belong to; the secret is sent to no other.
    issuer: str | None = None


class VendorAppView(BaseModel):
    """A connector's vendor app as the vendor-app routes answer it: never the secret, only whether one is set.

    ``token_endpoint_auth_method`` and ``secret_set`` are ``None`` only of an app removed that no key opened.
    """

    client_id: str
    token_endpoint_auth_method: Literal["client_secret_post", "client_secret_basic", "none"] | None
    issuer: str
    secret_set: bool | None


#: The client a sign-in with none stored gets: ``document`` the platform's client-identity document,
#: ``dynamic`` one registered at the sign-in service, ``none`` neither.
AutomaticClient = Literal["document", "dynamic", "none"]


class VendorAppDiscoveryView(BaseModel):
    """``GET …/vendor-app/discovery``: the sign-in services, the redirect URIs and the client a sign-in gets."""

    authorization_servers: list[str]
    # The addresses an app registered by hand must allow: the callback on each origin a sign-in starts from.
    redirect_uris: list[str]
    client_set: bool
    automatic_client: AutomaticClient
