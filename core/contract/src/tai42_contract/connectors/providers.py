"""The connector block — the recipe a plugin item ships for making a connection.

Pure pydantic models describing a connector, its ways to connect, its sub-services, MCP
server endpoints, OAuth sign-in, and the fields a person fills. Descriptors are
validated when built so a misconfigured provider fails loudly rather than at
first user click. Every model refuses an unknown key (``extra="forbid"``), naming
it, so a misspelled field fails loudly instead of being dropped.
"""

from __future__ import annotations

import re
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tai42_contract.connectors.way_hosts import WayHost, check_way_hosts, unnamed_keys
from tai42_contract.urls import check_web_url, is_loopback_host

# Canonical slug rule (connector id, way id, sub_service, field key): lowercase,
# must start with a letter, then alphanumerics/underscores. ``connectors.models``
# imports this — defined here (the lower layer) to avoid an import cycle.
SLUG_RE = re.compile(r"^[a-z][a-z0-9_]*$")

#: How many connections of a connector a principal may hold: ``one`` (the principal and the
#: connector identify it) or ``many`` (each chosen by name).
ConnectorCardinality = Literal["one", "many"]


# -- Models ------------------------------------------------------------------


class McpServerDescriptor(BaseModel):
    """MCP server endpoint for one sub-service.

    Transport is either ``http`` (hosted out-of-band, set ``url``)
    or ``stdio`` (launched as a child process, set ``command`` + ``args``).
    Exactly one configuration is allowed: ``url`` xor (``command`` + ``args``).
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["http", "stdio"] = "http"
    url: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    extra_headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str | None) -> str | None:
        if not value:
            return None
        if not value.startswith(("http://", "https://")):
            raise ValueError("MCP server url must use http(s):// scheme")
        return value

    def model_post_init(self, _ctx: Any) -> None:
        """Enforce the transport rule: ``url`` for http, ``command`` + ``args`` for stdio."""
        if self.type == "stdio":
            if not self.command:
                raise ValueError("stdio MCP server requires command")
            if self.url or self.extra_headers:
                raise ValueError("stdio MCP server must not set url/extra_headers")
        else:
            if not self.url:
                raise ValueError(f"{self.type} MCP server requires url")
            if self.command or self.args or self.env:
                raise ValueError(f"{self.type} MCP server must not set command/args/env")


class ConfigFieldSpec(BaseModel):
    """One field a person fills when connecting a ``form`` way.

    ``target`` picks the injection channel and MUST match the server transport
    (``env`` for stdio, ``header`` for http). ``secret`` flags a value
    masked in the UI and never logged; ``required`` gates connect-time validation.
    """

    model_config = ConfigDict(extra="forbid")

    key: str
    label: str = Field(min_length=1)
    target: Literal["env", "header"]
    required: bool = True
    secret: bool = False

    @field_validator("key")
    @classmethod
    def _check_key(cls, value: str) -> str:
        if not SLUG_RE.match(value):
            raise ValueError("config field key must match ^[a-z][a-z0-9_]*$")
        return value


class SubServiceDescriptor(BaseModel):
    """One sub-service a provider exposes, with its scopes and a single launch path."""

    model_config = ConfigDict(extra="forbid")

    id: str
    display_name: str
    description: str = ""
    # Required non-empty under a declared oauth sign-in, optional under a discovered one,
    # unused by a form way. Enforced at the ConnectorDescriptor level.
    scopes: list[str] = Field(default_factory=list)
    # Exactly one launch path: either a fully-declared ``mcp_server``, OR a
    # pkg-launched stdio service via ``entry_point`` (the package/console-script,
    # e.g. "tai-mcp-google-gmail") with ``mcp_server`` left unset. In the latter
    # case the engine resolver synthesizes the stdio ``McpServerDescriptor``
    # (command/args) from the connector's ``pkg_manager`` + this ``entry_point`` —
    # so a pure-data plugin never pre-declares a half-built command and the
    # ``McpServerDescriptor`` stdio-requires-command invariant stays total.
    mcp_server: McpServerDescriptor | None = None
    entry_point: str | None = None

    @field_validator("id")
    @classmethod
    def _check_slug(cls, value: str) -> str:
        if not SLUG_RE.match(value):
            raise ValueError("sub-service id must match ^[a-z][a-z0-9_]*$")
        return value

    @model_validator(mode="after")
    def _check_launch_spec(self) -> SubServiceDescriptor:
        if (self.mcp_server is None) == (self.entry_point is None):
            raise ValueError(f"sub-service {self.id!r} must set exactly one of mcp_server / entry_point")
        return self


class OAuthEndpoints(BaseModel):
    """The OAuth endpoint URLs a sign-in declares: authorize, token exchange, and optional revoke."""

    model_config = ConfigDict(extra="forbid")

    authorize: str
    token: str
    revoke: str | None = None


def _check_https_issuer(value: str) -> str:
    check_web_url(value, field="issuer", schemes=("https", "http"))
    split = urlsplit(value)
    if split.scheme == "http" and not is_loopback_host(split.hostname or ""):
        raise ValueError("issuer must be an https URL, or http on a loopback host")
    return value


class OAuthSignIn(BaseModel):
    """The sign-in of an ``oauth`` way; it names no client — the vendor app is the deployment's.

    Declared: ``endpoints`` fixed and ``issuer`` the one sign-in service they belong to. Discovered:
    both unset, and the engine reads the sign-in services from the connector's one MCP server.
    """

    model_config = ConfigDict(extra="forbid")

    endpoints: OAuthEndpoints | None = None
    issuer: str | None = None
    extra_authorize_params: dict[str, str] = Field(default_factory=dict)

    @field_validator("issuer")
    @classmethod
    def _check_issuer(cls, value: str | None) -> str | None:
        return None if value is None else _check_https_issuer(value)

    @model_validator(mode="after")
    def _check_mode(self) -> OAuthSignIn:
        if (self.endpoints is None) != (self.issuer is None):
            raise ValueError("an oauth sign-in declares its endpoints and its issuer together, or neither")
        return self

    @property
    def is_discovered(self) -> bool:
        """Whether the sign-in is read from the connector's MCP server (no declared endpoints)."""
        return self.endpoints is None


class WayCredential(BaseModel):
    """What a connection made one way holds, and how it is obtained.

    ``oauth``: a grant obtained through ``oauth`` and no ``fields``. ``form``: the ``fields`` the
    person fills (a pasted token is a form of one secret field) and no ``oauth``.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["oauth", "form"]
    oauth: OAuthSignIn | None = None
    fields: list[ConfigFieldSpec] = Field(default_factory=list[ConfigFieldSpec])

    @model_validator(mode="after")
    def _check_kind(self) -> WayCredential:
        if self.kind == "oauth":
            if self.oauth is None:
                raise ValueError("an oauth credential requires its oauth sign-in")
            if self.fields:
                raise ValueError("an oauth credential takes no fields")
        elif self.oauth is not None:
            raise ValueError("a form credential takes no oauth sign-in")
        keys = [field.key for field in self.fields]
        if len(keys) != len(set(keys)):
            raise ValueError("a way's field keys must be unique")
        return self


class ConnectorWay(BaseModel):
    """One way to connect a connector: its ``id`` (what a connect names), its ``label``, its credential.

    ``hosts`` are the host names a connection made this way reaches from a session, over the way's
    non-secret fields; only an agent kind's sign-in connector declares them.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    label: str = Field(min_length=1)
    credential: WayCredential
    hosts: list[WayHost] = Field(default_factory=list[WayHost])

    @field_validator("hosts")
    @classmethod
    def _check_hosts(cls, value: list[WayHost]) -> list[WayHost]:
        return check_way_hosts(value)

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        if not SLUG_RE.match(value):
            raise ValueError("way id must match ^[a-z][a-z0-9_]*$")
        return value


def connector_ways_refusal(item: str, connector: ConnectorDescriptor) -> str | None:
    """The refusal of a connector's ways, naming ``item``; ``None`` when sound.

    A connector declaring no way or one way twice, and a way whose ``hosts`` read a key that is not
    one of its non-secret fields, are refused.
    """
    if not connector.ways:
        return f"plugin item {item}: connector {connector.id} declares no way"
    seen: set[str] = set()
    for way in connector.ways:
        if way.id in seen:
            return f"plugin item {item}: connector {connector.id} declares way {way.id} twice"
        seen.add(way.id)
        non_secret = {field.key for field in way.credential.fields if not field.secret}
        unnamed = unnamed_keys(way.hosts, non_secret)
        if unnamed:
            return (
                f"plugin item {item}: connector {connector.id} way {way.id} hosts name {unnamed[0]}, "
                "which is not a non-secret field of the way"
            )
    return None


class ConnectorDescriptor(BaseModel):
    """The connector block an item ships: its ``id``, its ways, and its sub-services.

    ``ways`` are offered in their order; a connection holds exactly one way's values. At most one
    way is ``oauth``: the connector's vendor app, one per connector, is that way's client.
    ``sub_services`` are the remote MCP servers or entry points the connector's connections reach
    (empty for an item that hands the connection to its own client). ``category`` is the seeded
    connector category the directory groups the connector under.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    category: str = "other"
    ways: list[ConnectorWay] = Field(default_factory=list[ConnectorWay])
    sub_services: dict[str, SubServiceDescriptor] = Field(default_factory=dict)
    # Provider-neutral package-launch spec for pkg-launched stdio sub-services
    # (those declaring ``entry_point`` instead of ``mcp_server``): the launcher and an
    # optional version/ref pin.
    pkg_manager: Literal["uvx", "npx"] | None = None
    pkg_version: str | None = None

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        if not SLUG_RE.match(value):
            raise ValueError("connector id must match ^[a-z][a-z0-9_]*$")
        return value

    @field_validator("sub_services")
    @classmethod
    def _check_sub_services(cls, value: dict[str, SubServiceDescriptor]) -> dict[str, SubServiceDescriptor]:
        for key, sub in value.items():
            if key != sub.id:
                raise ValueError(f"sub_services key {key!r} must match sub.id {sub.id!r}")
        return value

    def way(self, way_id: str) -> ConnectorWay | None:
        """The way ``way_id`` names, or ``None`` when the connector declares none of that id."""
        return next((way for way in self.ways if way.id == way_id), None)

    @property
    def oauth_way(self) -> ConnectorWay | None:
        """The connector's one ``oauth`` way, or ``None`` when every way is a form."""
        return next((way for way in self.ways if way.credential.kind == "oauth"), None)

    @property
    def sign_in(self) -> OAuthSignIn | None:
        """The sign-in of the connector's ``oauth`` way, or ``None`` when it has none."""
        way = self.oauth_way
        return None if way is None else way.credential.oauth

    @property
    def is_discovered(self) -> bool:
        """Whether the connector's sign-in is discovered from its MCP server."""
        sign_in = self.sign_in
        return sign_in is not None and sign_in.is_discovered

    @property
    def discovery_url(self) -> str:
        """The one MCP server URL every sub-service of a discovered sign-in shares.

        Raises ``RuntimeError`` for a connector whose sign-in is not discovered (a caller bug).
        """
        if not self.is_discovered:
            raise RuntimeError(f"connector {self.id!r} has no discovered sign-in: it has no discovery URL")
        first = next(iter(self.sub_services.values()))
        if first.mcp_server is None or first.mcp_server.url is None:
            raise RuntimeError(f"connector {self.id!r} has no http mcp_server url")
        return first.mcp_server.url

    def _check_entry_point_launcher(self) -> None:
        if any(sub.entry_point for sub in self.sub_services.values()) and not self.pkg_manager:
            raise ValueError("a connector with a pkg-launched (entry_point) sub-service requires pkg_manager")

    def _check_sign_in(self) -> None:
        oauth_ways = [way for way in self.ways if way.credential.kind == "oauth"]
        if len(oauth_ways) > 1:
            raise ValueError(f"connector {self.id!r} declares more than one oauth way; its vendor app serves one")
        sign_in = self.sign_in
        if sign_in is None:
            return
        if sign_in.is_discovered:
            urls: set[str] = set()
            for sub in self.sub_services.values():
                server = sub.mcp_server
                if server is None or server.type != "http" or server.url is None:
                    raise ValueError(
                        f"a discovered sign-in: sub-service {sub.id!r} must declare an http mcp_server "
                        "(no entry_point or stdio)"
                    )
                urls.add(server.url)
            if len(urls) != 1:
                raise ValueError(
                    f"a discovered sign-in: the sub-services must share one mcp_server url (got {sorted(urls)})"
                )
        else:
            for sub in self.sub_services.values():
                if not sub.scopes:
                    raise ValueError(f"oauth sub-service {sub.id!r} scopes must be non-empty")

    def _check_form_targets(self) -> None:
        # A form field's ``target`` must match the transport channel of every sub-service
        # (stdio -> env, http -> header), so a form way over sub-services uses one channel.
        if not self.sub_services:
            return
        channels = {
            "env" if (sub.mcp_server is None or sub.mcp_server.type == "stdio") else "header"
            for sub in self.sub_services.values()
        }
        for way in self.ways:
            if not way.credential.fields:
                continue
            if len(channels) != 1:
                raise ValueError(
                    f"way {way.id!r} with fields must reach one transport channel across sub-services "
                    f"(got {sorted(channels)})"
                )
            channel = next(iter(channels))
            for field in way.credential.fields:
                if field.target != channel:
                    raise ValueError(
                        f"way {way.id!r} field {field.key!r} target {field.target!r} must match the "
                        f"transport channel {channel!r}"
                    )

    @model_validator(mode="after")
    def _check_recipe(self) -> ConnectorDescriptor:
        self._check_entry_point_launcher()
        self._check_sign_in()
        self._check_form_targets()
        return self
