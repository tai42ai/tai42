"""The connector block — the one declaration that names a connector, whatever its source.

Pure pydantic models describing a connector, its ways to connect, its sub-services, MCP
server endpoints, OAuth sign-in, and the fields a person fills. Descriptors are
validated when built so a misconfigured provider fails loudly rather than at
first user click. Every model refuses an unknown key (``extra="forbid"``), naming
it, so a misspelled field fails loudly instead of being dropped.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any, Literal, LiteralString, cast, override
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)
from pydantic_core import InitErrorDetails, PydanticCustomError

from tai42_contract.chosen_name import chosen_name_refusal
from tai42_contract.connectors.way_hosts import WayHost, check_way_hosts, unnamed_keys
from tai42_contract.ownership.kinds import KindNoun
from tai42_contract.urls import check_web_url, is_loopback_host

# Canonical slug rule (connector id, way id, sub_service, field key): lowercase,
# must start with a letter, then alphanumerics/underscores.
SLUG_RE = re.compile(r"^[a-z][a-z0-9_]*\Z")

#: The longest connector or sub-service id a plugin item declares.
MAX_ITEM_ID_LENGTH = 32

#: The most sub-services a connector declares and a connection holds.
MAX_SUB_SERVICES = 64

#: How many connections of a connector a principal may hold: ``one`` (the principal and the
#: connector identify it) or ``many`` (each chosen by name).
ConnectorCardinality = Literal["one", "many"]

#: What a way's connection holds: ``oauth`` a grant of the way's sign-in service; ``form`` the values
#: the person fills; ``none`` nothing; ``external`` a credential a page of the connector's plugin yields.
CredentialKind = Literal["oauth", "form", "none", "external"]


# -- Models ------------------------------------------------------------------


class LaunchPrepare(BaseModel):
    """What a ``sandbox`` launch runs in its directory once, before it is first started.

    ``command`` is the program and its arguments; ``keeps`` are the files it writes that are kept.
    """

    model_config = ConfigDict(extra="forbid")

    command: list[str] = Field(min_length=1)
    keeps: list[str] = Field(default_factory=list)


class McpServerDescriptor(BaseModel):
    """MCP server endpoint for one sub-service, by one of three launches.

    ``http`` is hosted out-of-band (``url``, ``extra_headers``). ``stdio`` is a child process on
    the host and ``sandbox`` a process in a person's sandbox session (``command``, ``args``,
    ``env``); a ``sandbox`` launch alone has ``files``, the texts a start puts in place for the
    process, each named in ``args`` by its path in ``files``, and ``prepare``.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["http", "stdio", "sandbox"] = "http"
    url: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    extra_headers: dict[str, str] = Field(default_factory=dict)
    files: dict[str, str] = Field(default_factory=dict)
    prepare: LaunchPrepare | None = None

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str | None) -> str | None:
        if not value:
            return None
        if not value.startswith(("http://", "https://")):
            raise ValueError("MCP server url must use http(s):// scheme")
        return value

    @override
    def model_post_init(self, _ctx: Any) -> None:
        """Enforce that the launch has what its ``type`` needs and nothing of another's."""
        if self.type == "http":
            if not self.url:
                raise ValueError("http MCP server requires url")
            if self.command or self.args or self.env:
                raise ValueError("http MCP server must not set command/args/env")
        else:
            if not self.command:
                raise ValueError(f"{self.type} MCP server requires command")
            if self.url or self.extra_headers:
                raise ValueError(f"{self.type} MCP server must not set url/extra_headers")
        if self.type != "sandbox" and (self.files or self.prepare):
            raise ValueError(f"{self.type} MCP server must not set files/prepare")


class ConfigFieldSpec(BaseModel):
    """One field a person fills when connecting a ``form`` or an ``external`` way.

    ``target`` picks the injection channel and MUST match the server transport
    (``env`` for stdio, sandbox and a connector with no sub-service, ``header`` for http).
    ``name`` is the header or variable the value is sent as, the ``key`` when unset, and
    ``prefix`` the text put before the value as sent. ``secret`` flags a value
    masked in the UI and never logged; ``required`` gates connect-time validation.
    """

    model_config = ConfigDict(extra="forbid")

    key: str
    label: str = Field(min_length=1)
    target: Literal["env", "header"]
    name: str | None = None
    prefix: str = ""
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
    # unused by any other way. Enforced at the ConnectorDescriptor level.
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


def _check_sign_in_address(value: str, *, name: str) -> str:
    named = f"{name} {value!r}"
    check_web_url(value, field=named, schemes=("https", "http"))
    split = urlsplit(value)
    if split.scheme == "http" and not is_loopback_host(split.hostname or ""):
        raise ValueError(f"{named} must be an https URL, or http on a loopback host")
    return value


class OAuthEndpoints(BaseModel):
    """The OAuth endpoint URLs a sign-in declares: authorize, token exchange, and optional revoke."""

    model_config = ConfigDict(extra="forbid")

    authorize: str
    token: str
    revoke: str | None = None

    @field_validator("authorize", "token", "revoke")
    @classmethod
    def _check_address(cls, value: str | None, info: ValidationInfo) -> str | None:
        return None if value is None else _check_sign_in_address(value, name=str(info.field_name))


class OAuthSignIn(BaseModel):
    """The sign-in of an ``oauth`` way; it names no client — the vendor app is the deployment's.

    Declared: ``endpoints`` fixed and ``issuer`` the one sign-in service they belong to. Discovered:
    both unset, and the engine reads the sign-in services from the connector's one MCP server.
    ``dead_grant_errors`` are the error codes, beside the standard's ``invalid_grant``, by which the
    sign-in service refuses a grant that is dead.
    """

    model_config = ConfigDict(extra="forbid")

    endpoints: OAuthEndpoints | None = None
    issuer: str | None = None
    extra_authorize_params: dict[str, str] = Field(default_factory=dict)
    dead_grant_errors: list[str] = Field(default_factory=list)

    @field_validator("issuer")
    @classmethod
    def _check_issuer(cls, value: str | None) -> str | None:
        return None if value is None else _check_sign_in_address(value, name="issuer")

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
    person fills (a pasted token is a form of one secret field). ``none``: nothing. ``external``: what
    the way's page yields, beside the ``fields`` the person fills before it opens.
    """

    model_config = ConfigDict(extra="forbid")

    kind: CredentialKind
    oauth: OAuthSignIn | None = None
    fields: list[ConfigFieldSpec] = Field(default_factory=list[ConfigFieldSpec])

    @model_validator(mode="after")
    def _check_kind(self) -> WayCredential:
        if self.kind == "oauth":
            if self.oauth is None:
                raise ValueError("an oauth credential requires its oauth sign-in")
        elif self.oauth is not None:
            raise ValueError(f"a credential of kind {self.kind} takes no oauth sign-in")
        if self.kind in ("oauth", "none") and self.fields:
            raise ValueError(f"a credential of kind {self.kind} takes no fields")
        keys = [field.key for field in self.fields]
        if len(keys) != len(set(keys)):
            raise ValueError("a way's field keys must be unique")
        return self


class ConnectorWay(BaseModel):
    """One way to connect a connector: its ``id`` (what a connect names), its ``label``, its credential.

    ``hosts`` are the host names a connection made this way reaches from a session, over the way's
    non-secret fields; only an agent kind's sign-in connector declares them. ``page`` is an
    ``external`` way's page, under the item's mounted routes. ``setting`` is a setting the item
    declares: the way is offered only while the deployment sets it.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    label: str = Field(min_length=1)
    credential: WayCredential
    hosts: list[WayHost] = Field(default_factory=list[WayHost])
    page: str | None = None
    setting: str | None = None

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

    @model_validator(mode="after")
    def _check_page(self) -> ConnectorWay:
        if (self.credential.kind == "external") != (self.page is not None):
            raise ValueError("an external way names its page, and no other way does")
        return self


class ConnectorNoun(KindNoun):
    """The word for ``one`` of a connector's connections and for ``many``."""

    model_config = ConfigDict(extra="forbid")


class DetailsLabel(BaseModel):
    """The ``label`` a fact of a connection's details is shown by, the fact named by its ``key``."""

    model_config = ConfigDict(extra="forbid")

    key: str
    label: str


class ConnectorLines(BaseModel):
    """A connector's own copy: ``about`` where its server runs, ``connect`` what a person reads as they connect."""

    model_config = ConfigDict(extra="forbid")

    about: str | None = None
    connect: str | None = None


class ConnectorDescriptor(BaseModel):
    """A connector's declaration: its ``id``, its words, its ways, and its sub-services.

    ``ways`` are offered in their order; a connection holds exactly one way's values. At most one
    way is ``oauth``: the connector's vendor app, one per connector, is that way's client.
    ``sub_services`` are the remote MCP servers or entry points the connector's connections reach
    (empty for an item that hands the connection to its own client). ``category`` is the seeded
    connector category the directory groups the connector under. ``noun`` names its connections in
    every text; ``details_labels`` name the facts in a connection's details, one without a label
    shown by its key. ``session_ttl`` is how long a connection made with it lives without being used, in
    seconds or as an ISO-8601 duration; the installation's value where none is declared. A plugin item's
    ``cardinality`` is the one its kind gives, written by the install.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    category: str = "other"
    noun: ConnectorNoun = Field(default_factory=lambda: ConnectorNoun(one="connection", many="connections"))
    cardinality: ConnectorCardinality = "one"
    ways: list[ConnectorWay] = Field(default_factory=list[ConnectorWay])
    sub_services: dict[str, SubServiceDescriptor] = Field(default_factory=dict, max_length=MAX_SUB_SERVICES)
    # Provider-neutral package-launch spec for pkg-launched stdio sub-services
    # (those declaring ``entry_point`` instead of ``mcp_server``): the launcher and an
    # optional version/ref pin.
    pkg_manager: Literal["uvx", "npx"] | None = None
    pkg_version: str | None = None
    details_labels: list[DetailsLabel] = Field(default_factory=list[DetailsLabel])
    lines: ConnectorLines = Field(default_factory=ConnectorLines)
    session_ttl: timedelta | None = Field(default=None, gt=timedelta(0))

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
        """The connector's one ``oauth`` way, or ``None`` when no way is one."""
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
                        "(no entry_point, stdio or sandbox)"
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

    def _check_field_targets(self) -> None:
        # A field's ``target`` must match the transport channel of every sub-service
        # (http -> header, a launched process -> env), so a way over sub-services uses one channel.
        if not self.sub_services:
            if any(field.target == "header" for way in self.ways for field in way.credential.fields):
                raise ValueError("a field's target names no server")
            return
        channels = {
            "header" if (sub.mcp_server is not None and sub.mcp_server.type == "http") else "env"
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
        self._check_field_targets()
        return self


def connector_ways_refusal(source: str, connector: ConnectorDescriptor) -> str | None:
    """The refusal of a connector's ways, prefixed by ``source``; ``None`` when sound.

    ``source`` names where the declaration is read from: ``plugin item <item>`` or ``connector <name>``.
    A connector declaring no way or one way twice, and a way whose ``hosts`` read a key that is not
    one of its non-secret fields, are refused.
    """
    if not connector.ways:
        return f"{source}: connector {connector.id} declares no way"
    seen: set[str] = set()
    for way in connector.ways:
        if way.id in seen:
            return f"{source}: connector {connector.id} declares way {way.id} twice"
        seen.add(way.id)
        non_secret = {field.key for field in way.credential.fields if not field.secret}
        unnamed = unnamed_keys(way.hosts, non_secret)
        if unnamed:
            return (
                f"{source}: connector {connector.id} way {way.id} hosts name {unnamed[0]}, "
                "which is not a non-secret field of the way"
            )
    return None


def _item_id_refusal(kind: str, value: str) -> str | None:
    refusal = chosen_name_refusal(kind, value)
    if refusal is None and len(value) > MAX_ITEM_ID_LENGTH:
        return f"{kind} name {value} is longer than {MAX_ITEM_ID_LENGTH} characters"
    return refusal


def item_connector_refusal(item: str, connector: ConnectorDescriptor) -> str | None:
    """The refusal of the connector plugin item ``item`` ships, by its ids then its ways; ``None`` when sound."""
    source = f"plugin item {item}"
    ids = [("connector", connector.id), *(("sub-service", sub_id) for sub_id in connector.sub_services)]
    for kind, value in ids:
        refusal = _item_id_refusal(kind, value)
        if refusal is not None:
            return f"{source}: {refusal}"
    return connector_ways_refusal(source, connector)


def sourced_refusal(source: str, refused: ValidationError) -> ValidationError:
    """``refused`` with each refusal's text prefixed ``<source>: ``, its place, type and input kept."""
    errors: list[InitErrorDetails] = []
    for error in refused.errors(include_url=False):
        kind = error["type"]
        details = InitErrorDetails(type=kind, loc=error["loc"], input=error["input"])
        if kind == "value_error":
            details["ctx"] = {"error": ValueError(f"{source}: {error.get('ctx', {})['error']}")}
        else:
            # A built-in type words itself; a custom error of the same type carries the prefixed text.
            text = f"{source}: {error['msg']}"
            details["type"] = PydanticCustomError(
                cast(LiteralString, kind), cast(LiteralString, text), error.get("ctx")
            )
        errors.append(details)
    return ValidationError.from_exception_data(refused.title, errors)


def read_item_connector(item: str | None, value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
    """What ``handler`` reads of ``value``, plugin item ``item``'s connector, each refusal naming the item.

    ``item`` is ``None`` where the item's own name was refused: the refusals then stand as they are.
    """
    try:
        return handler(value)
    except ValidationError as refused:
        if item is None:
            raise
        raise sourced_refusal(f"plugin item {item}", refused) from None
