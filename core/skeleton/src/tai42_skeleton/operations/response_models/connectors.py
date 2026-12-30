"""Response models of the connectors' operations and of the connections'.

A connector's view, whole and to one for whom it is connectable alone; the connect outcome, a connection's
share and the KEK re-encrypt sweep.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, RootModel
from tai42_contract.connectors.models import AutomaticClient, ConnectionFlowView, StartConnectResponse
from tai42_contract.connectors.providers import (
    ConnectorCardinality,
    ConnectorLines,
    ConnectorNoun,
    CredentialKind,
    DetailsLabel,
)
from tai42_contract.connectors.types import ConnectorTypeFacts, FormCredential, NoCredential, OAuthCredential

from tai42_skeleton.connectors.oauth.client import ClientAuthMethod
from tai42_skeleton.connectors.store.catalog_store import ConnectorCategory
from tai42_skeleton.operations.ownership_acts import SharedRecordView

ClientCredentials = Literal["set", "not set"]


# -- a connector ------------------------------------------------------------------------------------


class MarketplaceSourceView(BaseModel):
    """The installed item a connector is of."""

    kind: Literal["marketplace"] = "marketplace"
    item: str
    plugin: str


class CustomSourceView(BaseModel):
    """The record of a custom connector: its type, whose it is, and what it runs under.

    ``mine`` is whether the caller may do its owner's acts.
    """

    kind: Literal["custom"] = "custom"
    type: str
    owner: str
    owner_display_name: str
    visibility: Literal["private", "shared"]
    shared_with: list[str] | Literal["*"] | None
    enabled: bool
    mine: bool
    sandbox_profile: str | None
    runs_as: str | None
    session_ttl_seconds: int | None


class ConnectableSourceView(BaseModel):
    """Whose a custom connector is, to one for whom it is connectable alone."""

    kind: Literal["custom"] = "custom"
    owner_display_name: str


class WayFieldView(BaseModel):
    """One value a person enters: ``name`` is the header or the variable it is sent as."""

    key: str
    name: str
    label: str
    secret: bool
    required: bool
    prefix: str


class ConnectorWayView(BaseModel):
    """One way of a connector this deployment offers.

    ``issuer`` and ``automatic_client`` are an ``oauth`` way's: the sign-in service, and the client a sign-in
    gets where none is stored. Both are null where only a discovery tells them.
    """

    id: str
    label: str
    kind: CredentialKind
    fields: list[WayFieldView]
    issuer: str | None
    automatic_client: AutomaticClient | None


class ConnectableSubServiceView(BaseModel):
    """One sub-service of a connector: ``title`` is the one its server is mounted under."""

    id: str
    title: str
    display_name: str
    description: str
    scopes: list[str]


class SubServiceLaunchView(BaseModel):
    """How a sub-service's server is reached; ``url`` is an ``http`` one's."""

    type: Literal["http", "stdio", "sandbox"]
    url: str | None


class SubServiceView(ConnectableSubServiceView):
    """One sub-service of a connector with its launch."""

    launch: SubServiceLaunchView


class ConnectorFactsView(BaseModel):
    """What every view of a connector says.

    ``client_credentials`` is whether its sign-in client is stored, null without an ``oauth`` way.
    """

    id: str
    name: str
    display_name: str
    description: str
    icon_url: str | None
    category: str
    cardinality: ConnectorCardinality
    noun: ConnectorNoun
    ways: list[ConnectorWayView]
    client_credentials: ClientCredentials | None


class ConnectorView(ConnectorFactsView):
    """A connector in the caller's reach.

    ``exclude_tools`` are the tools a custom connector does not offer, by its server's own names, null to all but its
    maker. ``others_connected`` is how many connections of it, none revoked, other people hold, null to all but the
    maker of a custom one and an administrator on an installed one. ``connection_settings_schema`` is the JSON schema
    of what one of its connections may set for itself, null where that is nothing.
    """

    source: MarketplaceSourceView | CustomSourceView
    sub_services: list[SubServiceView]
    details_labels: list[DetailsLabel]
    connection_settings_schema: dict[str, Any] | None
    exclude_tools: list[str] | None
    others_connected: int | None


class ConnectableConnectorView(ConnectorFactsView):
    """A connector out of the caller's reach that a thing they may use holds: what connecting it takes."""

    source: ConnectableSourceView
    sub_services: list[ConnectableSubServiceView]
    lines: ConnectorLines
    listing: Literal["connect", "write"]
    connectable: Literal[True] = True


class ConnectorToolView(BaseModel):
    """One tool of a kept listing: ``name`` the server's own, ``served_name`` the one it is called by.

    ``offered`` is whether the connector's pick keeps it, ``skipped`` why it is not served though offered.
    """

    sub_service: str
    name: str
    served_name: str
    offered: bool
    skipped: str | None


class ConnectorDetailView(ConnectorView):
    """A connector in the caller's reach with the tools of its kept listings."""

    tools: list[ConnectorToolView]


class SignInClientView(BaseModel):
    """The stored sign-in client of a custom connector, less its secret."""

    client_id: str
    token_endpoint_auth_method: ClientAuthMethod


class NoCredentialView(NoCredential):
    """A custom connector's ``none`` credential, with the sign-in client stored for it."""

    client: SignInClientView | None


class OAuthCredentialView(OAuthCredential):
    """A custom connector's ``oauth`` credential, with the sign-in client stored for it."""

    client: SignInClientView | None


class FormCredentialView(FormCredential):
    """A custom connector's ``form`` credential, with the sign-in client stored for it."""

    client: SignInClientView | None


class CustomConnectorDetailView(ConnectorDetailView):
    """A custom connector in the caller's reach, with what its maker declared.

    In ``definition`` a ``connectors`` field holds ``{id, display_name, owner_display_name}`` and a ``variables``
    field ``{name, secret, owner_display_name}`` per name, read in the reach of the connector's owner: the rest is
    null for one out of it.
    """

    definition: dict[str, Any]
    credential: NoCredentialView | OAuthCredentialView | FormCredentialView
    lines: ConnectorLines


class OneConnectorView(RootModel[CustomConnectorDetailView | ConnectorDetailView | ConnectableConnectorView]):
    """One connector: a custom one, an installed one, or one connectable alone."""


class ConnectorTypeView(ConnectorTypeFacts):
    """A connector type, and why this deployment does not run its launch, null where it does."""

    unavailable_reason: str | None


class ConnectorsView(BaseModel):
    """The connectors the caller reaches or may connect, by display name, and what a new one is made with.

    ``redirect_uris`` are the callback addresses a sign-in client must allow.
    """

    connectors: list[ConnectorView | ConnectableConnectorView]
    categories: list[ConnectorCategory]
    types: list[ConnectorTypeView]
    redirect_uris: list[str]


class ConnectorEditResult(BaseModel):
    """The connector as an edit left it, and how many connections the edit ended."""

    connector: ConnectorView
    revoked_connections: int


class ConnectorDeleteResult(BaseModel):
    """How many connections a connector's delete ended."""

    revoked_connections: int


class ConnectorDiscoveryRequest(BaseModel):
    """The address of the server to ask."""

    model_config = ConfigDict(extra="forbid")

    url: str


class DiscoveredSignInView(BaseModel):
    """The sign-in a server publishes, and the client a person's sign-in gets with none stored."""

    issuer: str
    resource: str
    scopes: list[str]
    automatic_client: AutomaticClient


class ConnectorDiscoveryView(BaseModel):
    """What a server answered: its sign-in, null where it publishes none, and a name for it."""

    sign_in: DiscoveredSignInView | None
    name_hint: str


# -- a connection -----------------------------------------------------------------------------------


class StartConnectOutcome(RootModel[StartConnectResponse | ConnectionFlowView]):
    """A connect or a reconnect.

    The URL an ``oauth`` or ``external`` way opens (``StartConnectResponse``), or the connection a
    ``form`` or ``none`` way made with what the flow says of the connect ask it named
    (``ConnectionFlowView``).
    """


class ConnectionShareView(SharedRecordView):
    """A connection's sharing after a share, and the connection of its connector the share replaced, if any."""

    replaced_connection_id: str | None


class ConnectorReencryptResult(BaseModel):
    """The KEK re-encrypt sweep's outcome, for the connection tokens, the client credentials and the secret variables.

    ``scanned`` connection blobs split into ``reencrypted`` (rewritten under the current KEK), ``skipped``
    (already under the current key), and ``failed`` (no configured key could open them, or compare-and-set
    contention was not resolved); ``failed_connection_ids`` names each failed connection. The ``clients_*``
    counts split the stored OAuth client blobs the same way, ``failed_client_row_ids`` naming each failed
    client row. The ``variables_*`` counts split the secret variables the same way, one that holds no value among
    the skipped, ``failed_variable_names`` naming each failed variable. ``cas_retries`` counts the
    compare-and-set retries concurrent writers forced in the three tables.
    """

    scanned: int
    reencrypted: int
    skipped: int
    failed: int
    failed_connection_ids: list[str]
    clients_scanned: int
    clients_reencrypted: int
    clients_skipped: int
    clients_failed: int
    failed_client_row_ids: list[str]
    variables_scanned: int
    variables_reencrypted: int
    variables_skipped: int
    variables_failed: int
    failed_variable_names: list[str]
    cas_retries: int
