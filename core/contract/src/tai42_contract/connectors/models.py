"""Connection domain models + wire models.

- ``ConnectionRecord``: the owned record the token store encrypts (one AES-GCM blob per
  connection: its owner and sharing, its way, its tokens or form values, its state).
- ``ConnectorRef``: the back-reference on a managed manifest entry — the connector and the
  sub-service it serves. Credentials never live in the manifest; the platform resolves the
  acting principal's connection on each request.
- ``ResolvedConnection``: what the resolver hands an item at the moment of use.
- The ``*View`` / ``*Request`` / ``*Response`` models are the wire shape of
  ``/api/connections/*`` and the marketplace's vendor-app routes (narrower than the
  persisted record — no tokens).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import ClassVar, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

from tai42_contract.connectors.providers import SLUG_RE, ConfigFieldSpec, ConnectorCardinality
from tai42_contract.ownership.kinds import SHARED_CONNECTION_KIND_KEY, KindNoun, OwnedKind, OwnershipLevel
from tai42_contract.ownership.record import OwnedRecord

# Outcome of the best-effort upstream token revoke during disconnect. Shared by
# the wire model (``DisconnectResponse``) and its service twin (``DisconnectResult``).
UpstreamRevokeOutcome = Literal["success", "failed", "skipped"]

# --- Shared identifier validators ---------------------------------------

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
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

#: A connection's state: ``connected`` used; ``expired`` refreshed at its next use; ``revoked``
#: and ``error`` refused until its owner reconnects it.
ConnectionState = Literal["connected", "expired", "revoked", "error"]

#: The vendor's answer to the revocation of an OAuth grant a record no longer holds.
VendorRevocation = Literal["revoked", "skipped", "failed"]

#: The credential kind of the way a connection was made under.
CredentialKind = Literal["oauth", "form"]


class ConnectionGrant(BaseModel):
    """Where an OAuth grant of a discovered sign-in was obtained, so it is refreshed and revoked the same way.

    ``issuer`` is the authorization server that issued it, ``resource`` the protected-resource value
    the grant is bound to, ``client_id`` the client it was issued to. It holds no secret.
    """

    issuer: str
    resource: str | None = None
    client_id: str | None = None


class ConnectionRecord(OwnedRecord):
    """One connection: an owned record, encrypted and persisted by a ConnectorTokenStore.

    ``owner`` is the connecting principal; ``visibility`` ``private`` or ``shared`` (with ``*``,
    the deployment's fallback for its connector); ``enabled`` is always ``true`` — a connection's
    end is its ``state``. ``way`` is the id of the way it was made under and ``kind`` that way's
    credential kind. Validators run on decrypt AND on attribute assignment, so a malformed record
    fails loud at the load/mutation site.
    """

    ownership_kind: ClassVar[OwnedKind] = CONNECTION_KIND
    model_config = ConfigDict(validate_assignment=True, extra="forbid")

    connection_id: str
    connector_id: str = Field(min_length=1, max_length=64)
    way: str
    kind: CredentialKind

    # Display-only: from the OIDC id_token WITHOUT signature verification.
    # Never use as an auth key or authorization basis. None for a form connection.
    account_identity: str | None = None

    enabled_sub_services: list[str] = Field(default_factory=list, max_length=64)
    granted_scopes: list[str] = Field(default_factory=list)

    # SecretStr keeps tokens out of repr/logs/tracebacks. to_storage_json()
    # is the only path that exposes the plaintext (for the encrypt step).
    # All three are None for a form record.
    access_token: SecretStr | None = None
    refresh_token: SecretStr | None = None
    access_token_expires_at: datetime | None = None

    # Form only: the field values the person filled, by the way's field keys. SecretStr keeps
    # them out of repr/logs/tracebacks; to_storage_json() exposes the plaintext for the encrypt step.
    config_values: dict[str, SecretStr] = Field(default_factory=dict)

    state: ConnectionState = "connected"
    # The state's text: an ``error`` state's error, required; a ``revoked`` state's reason, where one is
    # given; ``None`` in every other state.
    state_text: str | None = None
    vendor_revocation: VendorRevocation | None = None

    # OAuth only. ``None``: the grant was obtained under a declared sign-in (no ``resource``).
    grant: ConnectionGrant | None = None
    # OAuth only: scopes a server said the token lacks; the next reconnect asks for them too.
    scopes_wanted: list[str] = Field(default_factory=list)

    created_at: datetime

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

    @field_validator("access_token_expires_at", "created_at")
    @classmethod
    def _ensure_tz_aware(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("datetime must be timezone-aware (UTC)")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def _check_state(self) -> ConnectionRecord:
        if not self.enabled:
            raise ValueError("a connection is never disabled: its end is its state")
        if self.state == "error" and self.state_text is None:
            raise ValueError("state_text is present where state is error")
        if self.state in ("connected", "expired") and self.state_text is not None:
            raise ValueError("state_text is absent where state is connected or expired")
        return self

    @model_validator(mode="after")
    def _check_credential(self) -> ConnectionRecord:
        if self.kind == "oauth":
            # A revoked connection's grant is gone: it may hold no token.
            if not self.access_token and self.state != "revoked":
                raise ValueError("oauth connection requires an access token")
            if not self.account_identity:
                raise ValueError("oauth connection requires account_identity")
            if self.config_values:
                raise ValueError("oauth connection must not carry config_values")
        else:  # kind == "form"
            if (
                self.access_token is not None
                or self.refresh_token is not None
                or self.account_identity is not None
                or self.access_token_expires_at is not None
            ):
                raise ValueError("form connection must not carry tokens/identity/expiry")
            if self.grant is not None:
                raise ValueError("form connection must not carry a grant")
            if self.scopes_wanted:
                raise ValueError("form connection must not carry scopes_wanted")
        return self

    @property
    def shared(self) -> bool:
        """Whether this is the deployment's shared connection of its connector."""
        return self.visibility == "shared"

    @property
    def holds_grant(self) -> bool:
        """Whether this is an ``oauth`` connection still holding its grant's tokens (a revoked one may not)."""
        return self.kind == "oauth" and self.access_token is not None

    def to_storage_json(self) -> str:
        """Serialize with token plaintext exposed (for the encrypt step).

        Every other serializer keeps SecretStr redaction. Form records have null tokens.
        """
        data = self.model_dump(mode="json")
        data["access_token"] = self.access_token.get_secret_value() if self.access_token else None
        data["refresh_token"] = self.refresh_token.get_secret_value() if self.refresh_token else None
        data["config_values"] = {key: value.get_secret_value() for key, value in self.config_values.items()}
        return json.dumps(data)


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
    """The credential a resolved connection carries: an OAuth ``access_token`` or a form's ``fields``.

    Every value is a :class:`~pydantic.SecretStr`, kept out of repr/logs/tracebacks. ``fields`` is
    keyed by the way's field keys; where a value goes on a server is each field's ``target``.
    """

    access_token: SecretStr | None = None
    fields: dict[str, SecretStr] = Field(default_factory=dict)


class ResolvedConnection(BaseModel):
    """What the resolver hands at the moment of use; it lives no longer than the act that asked.

    ``id`` the connection, ``shared`` whether it is the deployment's shared one, ``way`` the way it
    was made under, ``expires_at`` its token's expiry (``None`` for a form connection), and the
    ``credential`` the item receives.
    """

    id: str
    connector_id: str
    shared: bool
    way: str
    enabled_sub_services: list[str]
    expires_at: datetime | None = None
    credential: ConnectionCredential


# --- Wire models (/api/connections/*) ------------------------------------


class SubServiceView(BaseModel):
    """Wire view of one sub-service a connector offers."""

    id: str
    display_name: str
    description: str = ""
    # The OAuth scopes this sub-service requests (empty under a form way).
    scopes: list[str] = Field(default_factory=list)


class ConnectorWayView(BaseModel):
    """One way of a connector as ``GET /api/connections/connectors`` reports it."""

    id: str
    label: str
    kind: CredentialKind
    fields: list[ConfigFieldSpec] = Field(default_factory=list[ConfigFieldSpec])


class ConnectorView(BaseModel):
    """One installed service with a connector: the item, the connector's ways and its cardinality."""

    id: str
    item: str
    display_name: str
    description: str = ""
    icon_url: str | None = None
    category: str
    cardinality: ConnectorCardinality
    ways: list[ConnectorWayView]
    sub_services: list[SubServiceView]


class ConnectorCategoryView(BaseModel):
    """One ``connector_category`` grouping row — the UI's label and sort key for its connectors."""

    id: str
    display_name: str
    sort_order: int


class ConnectorsResponse(BaseModel):
    """The directory of installed services that carry a connector, and the categories they group under."""

    connectors: list[ConnectorView]
    categories: list[ConnectorCategoryView]


class ConnectionView(BaseModel):
    """Wire view of one connection served by ``/api/connections/*``."""

    connection_id: str
    connector_id: str
    way: str
    kind: CredentialKind
    owner: str
    visibility: Literal["private", "shared"]
    account_identity: str | None = None
    state: ConnectionState
    state_text: str | None = None
    vendor_revocation: VendorRevocation | None = None
    # Whether the record holds the slot its ``visibility`` names, as the store's slot index holds it:
    # ``false`` on a record written beside the one its owner holds; null on a ``many`` connector's.
    holds_slot: bool | None
    enabled_sub_services: list[str]
    granted_scopes: list[str]
    # Scopes a server said the token lacks; the next reconnect asks for them.
    scopes_wanted: list[str] = Field(default_factory=list)
    # Sub-services whose MCP server did not answer a live reachability probe. Populated only on
    # the single-connection GET (the list is probe-free, so it is always empty there).
    unreachable_sub_services: list[str] = Field(default_factory=list)
    created_at: datetime


class ConnectionsListResponse(BaseModel):
    """The caller's own connections and the shared ones, with the count not ``connected``."""

    items: list[ConnectionView]
    total: int
    # Count of the listed connections whose ``state`` is not ``connected`` (independent of any
    # ``state`` filter or ``limit``) — the badge count the UI shows.
    unhealthy: int


class StartConnectRequest(BaseModel):
    """``POST /api/connections/start``: the connector, the way, a form way's fields, where the flow ends."""

    model_config = ConfigDict(extra="forbid")

    connector_id: str
    way: str | None = None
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


class ConnectAskOutcome(BaseModel):
    """What a connect flow that named an ask says of it: held by a step, or found ended; neither where answered."""

    # A step's hold: the text the person reads; the connection made, the ask open.
    ask_held: str | None = None
    # The answer door's text for an ask that ended since the flow's start; the connection made.
    ask_closed: str | None = None


class ConnectionFlowView(ConnectionView, ConnectAskOutcome):
    """A ``form`` way's connect or reconnect: the record, with what the flow says of the ask it named."""


class StartConnectResponse(BaseModel):
    """An ``oauth`` way's start: the caller opens ``authorize_url`` in a popup."""

    flow_id: str
    authorize_url: str


class PatchSubServicesRequest(BaseModel):
    """Request body to change a connection's enabled sub-services."""

    enabled_sub_services: list[str] = Field(min_length=1, max_length=64)
    # A same-origin path to land on after consent; omitted, the deployment's declared connections page.
    return_url: str | None = None


class PatchSubServicesResponse(BaseModel):
    """Wire response for a sub-service change, including any forked consent flow."""

    connection_id: str
    enabled_sub_services: list[str]
    consent_required: bool
    flow_id: str | None = None
    authorize_url: str | None = None


class DisconnectResponse(BaseModel):
    """Wire response for a disconnect, including the upstream revoke outcome."""

    connection_id: str
    upstream_revoke_outcome: UpstreamRevokeOutcome
    upstream_revoke_status: int | None = None


# --- Wire models (the marketplace's vendor-app routes and look-up) -------


class VendorAppRequest(BaseModel):
    """``PUT …/vendor-app``: the client of the app the administrator registered at the vendor."""

    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(min_length=1)
    client_secret: SecretStr | None = None
    token_endpoint_auth_method: Literal["client_secret_post", "client_secret_basic", "none"] | None = None
    # The sign-in service the credentials belong to; the secret is sent to no other.
    issuer: str | None = None


class VendorAppView(BaseModel):
    """A connector's vendor app as ``GET …/vendor-app`` answers it: never the secret, only whether one is set."""

    client_id: str
    token_endpoint_auth_method: Literal["client_secret_post", "client_secret_basic", "none"]
    issuer: str
    secret_set: bool


class VendorAppDiscoveryView(BaseModel):
    """``GET …/vendor-app/discovery``: the sign-in services, the redirect URI, whether a client is set."""

    authorization_servers: list[str]
    # The address an app registered by hand must allow; ``None`` where no sign-in can start
    # from the deployment's address.
    redirect_uri: str | None = None
    client_set: bool


class DiscoverAddressRequest(BaseModel):
    """``POST /api/marketplace/discover``: the address of an MCP server to look up."""

    model_config = ConfigDict(extra="forbid")

    address: str


class DiscoveredServerView(BaseModel):
    """What a look-up found: the server's protected resource and the sign-in service a new login would use."""

    url: str
    resource: str
    resource_name: str | None = None
    # The sign-in service a new login would use: the first the server lists.
    issuer: str
    # Every sign-in service the server lists, in its order.
    authorization_servers: list[str]
    registration_supported: bool
    # A login started from the origin of this request needs no client credentials from anyone.
    automatic_client: bool
    scopes_supported: list[str]
    suggested_id: str
    suggested_display_name: str
    # The address an app registered by hand must allow for sign-ins started from the origin of this
    # request; ``None`` when no sign-in can start from that origin.
    redirect_uri: str | None = None
