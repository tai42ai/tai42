"""Manifest contract: ``Manifest``, the ``*Config`` models, and the filter-predicate signatures.

The ``*Config`` models include the transport config ``TaiMCPConfig``.

The impl methods that build the derived lookup maps and run the include/exclude
filtering (``model_post_init`` + the private ``_build_*``/``_should_include``
helpers) are logic and stay with the impl — only the field shape, the model
validators, and the public predicate/query signatures are the contract.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Any, Literal, cast

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from tai42_contract.chosen_name import chosen_name_refusal
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import ConnectorRef

# One element inside an extension combo. A bare ``str`` names an extension with no
# author-bound config; a ``{"name": str, "config": dict}`` mapping binds
# per-application config to that extension, threaded to its factory at build time
# (e.g. ``ask_external``'s author-bound ``verifier``). The config is NEVER an
# LLM-facing tool param.
ExtensionElement = str | dict[str, Any]

# The transport kind of one MCP server. Each kind has exactly one address field:
# ``url`` is ``http`` (the HTTP wire protocol, streamable-http or SSE, follows the
# URL), ``uds`` is ``uds`` (a unix socket) and ``command`` is ``stdio`` (a launched
# child process).
MCPTransport = Literal["http", "uds", "stdio"]

# The transport kind each address field carries — the one owner of that mapping.
MCP_TRANSPORT_BY_ADDRESS: dict[str, MCPTransport] = {"url": "http", "uds": "uds", "command": "stdio"}


class BaseConfig(BaseModel):
    """Shared config fields: a ``title`` plus ``include``/``exclude`` selection lists."""

    # ``extra="forbid"`` (inherited by every block built on this base): an unknown
    # key inside a manifest block is a misconfig — fail loudly naming the key
    # rather than silently dropping it and leaving the meant field at its default.
    # An error shows no input: a row can hold a credential, in a header or an env value.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    title: str
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)


# The characters an HTTP client sends in a header value: visible ASCII, space and tab.
_HEADER_VALUE = re.compile(r"[\t\x20-\x7e]*")


def clean_header_value(value: str, source: str) -> str:
    """``value`` as an HTTP header value: the spaces, tabs and line breaks at its edges dropped.

    A value that is still no legal header value raises ``ValueError`` naming ``source``, the header
    or field it stands in, and never the value.
    """
    cleaned = value.strip(" \t\r\n")
    if _HEADER_VALUE.fullmatch(cleaned) is None:
        raise ValueError(
            f"{source} is not a legal header value: it holds a line break, a control character or a character "
            "outside ASCII"
        )
    return cleaned


class _RefusedHeader(str):
    """Stands in for a refused header value, so the refusal's input is this text and not the value."""

    __slots__ = ("reason",)

    def __new__(cls, reason: str) -> _RefusedHeader:
        refused = super().__new__(cls, "<hidden>")
        refused.reason = reason
        return refused


def _value_text(key: object, value: object) -> str:
    """The text of ``value``, held under ``key``, a boolean as YAML writes it.

    ``None`` and a value that is no single text, number, boolean or date raise ``ValueError`` naming the key.
    """
    if value is None:
        raise ValueError(f"value for key {key!r} must not be None")
    if isinstance(value, bool):
        return "true" if value else "false"
    if not isinstance(value, (str, int, float, date)):
        raise ValueError(f"value for key {key!r} must be a text, a number, a boolean or a date")  # noqa: TRY004 raised type is intentional: pydantic turns a ValueError alone into a refusal
    return value if isinstance(value, str) else str(value)


def _header_value(name: object, value: object) -> str:
    try:
        return clean_header_value(_value_text(name, value), f"header {name!r}")
    except ValueError as exc:
        return _RefusedHeader(str(exc))


def _refuse_header(value: object) -> object:
    if isinstance(value, _RefusedHeader):
        raise ValueError(value.reason)  # noqa: TRY004 raised type is intentional: the value is at fault, not its type
    return value


class MCPConfig(BaseModel):
    """Transport config for one MCP server: exactly one of ``url``/``uds``/``command``.

    The address field that is set decides the transport. ``type`` is optional; when
    given it must name the transport of that address (``http`` for ``url``, ``uds``
    for ``uds``, ``stdio`` for ``command``) — a disagreement is refused.
    """

    # ``extra="forbid"``: an unknown transport key is a misconfig — fail loudly
    # naming the key rather than silently dropping it.
    model_config = ConfigDict(extra="forbid")

    type: MCPTransport | None = None
    url: str | None = None
    uds: str | None = None
    command: str | None = None
    # A validator guarantees non-None for these three (None normalizes to the
    # empty container), so the annotations drop ``| None`` and stay honest.
    args: list[str] = Field(default_factory=list)
    headers: dict[str, Annotated[str, BeforeValidator(_refuse_header)]] = Field(default_factory=dict)
    env: dict[str, str] = Field(default_factory=dict)

    @field_validator("url", "uds", "command", mode="before")
    @classmethod
    def _empty_transport_to_none(cls, value: object) -> object:
        """Normalize an empty transport string to ``None``.

        So the transport gate and the ``is_*`` predicates agree that an empty
        value is "not set".
        """
        if value == "":
            return None
        return value

    @field_validator("args", mode="before")
    @classmethod
    def normalize_args(cls, value: object) -> list[str]:
        """Coerce a ``None`` ``args`` value to an empty list."""
        if value is None:
            return []
        return cast("list[str]", value)

    @field_validator("headers", "env", mode="before")
    @classmethod
    def normalize_dict_values(cls, value: object) -> dict[str, str]:
        """Coerce ``None`` to an empty dict and each value to its text, a ``None`` or nested one refused by its key."""
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError(f"Expected a dictionary, got {type(value).__name__}")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour

        # Keys pass through as-is; pydantic validates them against the field's
        # dict[str, str] annotation after this hook.
        return {key: _value_text(key, item) for key, item in cast("dict[str, object]", value).items()}

    # The last before-validator runs first: a refused value is replaced before any other check can echo it.
    @field_validator("headers", mode="before")
    @classmethod
    def _clean_headers(cls, value: object) -> object:
        """Put each header value under :func:`clean_header_value`, a refused one as its :class:`_RefusedHeader`."""
        if not isinstance(value, dict):
            return value
        return {name: _header_value(name, item) for name, item in cast("dict[object, object]", value).items()}

    @model_validator(mode="after")
    def _exactly_one_transport(self):
        """Reject manifests that set more than one transport field at once, or a ``type`` that disagrees.

        ``url`` / ``uds`` / ``command`` are mutually exclusive — the downstream
        MCP adapter dispatches on whichever is set first, so an entry with both
        ``url`` and ``command`` would behave inconsistently depending on
        iteration order at the call site. Zero-transport is intentionally
        permitted at construction (tests/partial fixtures build an empty
        MCPConfig then mutate it); the missing-transport case is caught later at
        call time by the outbound MCP adapter.

        ``args`` / ``env`` are launcher-only (require ``command``); ``headers`` is
        HTTP-only (requires ``url``). The check is permissive: empty containers
        count as "not set" — only a NON-EMPTY mismatched auxiliary field rejects.

        A set ``type`` must equal the transport of the set address field
        (:data:`MCP_TRANSPORT_BY_ADDRESS`); with no address set there is nothing
        for it to disagree with.
        """
        configured = [
            name
            for name, value in (
                ("url", self.url),
                ("uds", self.uds),
                ("command", self.command),
            )
            if value is not None
        ]
        if len(configured) > 1:
            raise ValueError(f"MCPConfig: exactly one of url/uds/command may be set; got {configured!r}")

        if configured:
            transport = configured[0]
            expected_type = MCP_TRANSPORT_BY_ADDRESS[transport]
            if self.type is not None and self.type != expected_type:
                raise ValueError(
                    f"MCPConfig: type={self.type!r} disagrees with the address "
                    f"``{transport}``, whose transport type is {expected_type!r}",
                )
            if transport != "command":
                if self.args:
                    raise ValueError(
                        f"MCPConfig: ``args`` is launcher-only and requires ``command``; got transport={transport!r}",
                    )
                if self.env:
                    raise ValueError(
                        f"MCPConfig: ``env`` is launcher-only and "
                        f"requires ``command``; got transport={transport!r} "
                        f"with env={list(self.env.keys())!r}",
                    )
            if transport != "url" and self.headers:
                raise ValueError(
                    f"MCPConfig: ``headers`` is HTTP-only and "
                    f"requires ``url``; got transport={transport!r} "
                    f"with headers={list(self.headers.keys())!r}",
                )

        return self


_EXTENSION_ELEMENT_SHAPE = "an extension element is a non-empty extension name or a {'name', 'config'} mapping"


def normalize_extension_element(member: object) -> ExtensionElement:
    """Validate one combo member and return it in canonical form, raising ``ValueError`` when malformed.

    A non-empty ``str`` is an extension name with no bound config. A ``dict`` binds author config
    and must carry a non-empty string ``name`` (registration is checked later) and a ``config``
    mapping, with no other keys.
    """
    if isinstance(member, str):
        if not member:
            raise ValueError(_EXTENSION_ELEMENT_SHAPE)
        return member
    if isinstance(member, dict):
        entry = cast("dict[str, object]", member)
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("an extension element must have a non-empty string 'name'")
        config = entry.get("config")
        if not isinstance(config, dict):
            raise ValueError(f"extension element {name!r} must carry a 'config' mapping")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
        extra = set(entry) - {"name", "config"}
        if extra:
            raise ValueError(f"extension element {name!r} has unexpected keys: {sorted(extra)!r}")
        return {"name": name, "config": dict(cast("dict[str, object]", config))}
    raise ValueError(_EXTENSION_ELEMENT_SHAPE)


_EXTENSION_COMBO_SHAPE = "an extension combo is a non-empty list of extension elements"


def normalize_extension_combo(combo: object) -> list[ExtensionElement]:
    """Validate one extension combo and return its elements in canonical form, raising ``ValueError`` when malformed.

    A combo is a non-empty list of extension elements; an element's refusal is
    :func:`normalize_extension_element`'s own.
    """
    if not isinstance(combo, list):
        raise ValueError(_EXTENSION_COMBO_SHAPE)  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
    if not combo:
        raise ValueError("an extension combo must not be empty; a combo names at least one extension")
    return [normalize_extension_element(element) for element in cast("list[object]", combo)]


ExtensionCombo = Annotated[list[ExtensionElement], BeforeValidator(normalize_extension_combo)]
"""One extension combo as a model field: the raw value is judged by :func:`normalize_extension_combo`."""


def _normalize_combo(key: str, combo: object) -> list[ExtensionElement]:
    try:
        return normalize_extension_combo(combo)
    except ValueError as exc:
        raise ValueError(f"extensions[{key!r}]: {exc}") from exc


class ExtensionsConfigMixin(BaseModel):
    """Carries the ``extensions`` attachment map for config kinds that support clip-on extensions.

    Mixed into ``ToolsConfig`` and ``TaiMCPConfig``.

    ``extensions`` maps a tool base-name to the extension combo(s) attached to
    it, applied AFTER selection and independent of ``include``/``exclude``. The
    stored shape is always ``tool -> list-of-combos``
    (``dict[str, list[list[ExtensionElement]]]``) so resolution reads ONE shape
    regardless of how the YAML was written; each combo element is an extension
    name or a ``{"name", "config"}`` mapping binding author config to it. The
    normalizing validator wraps a flat combo and rejects malformed input loudly.
    """

    # ``extra="forbid"`` (inherited by every block mixing this in): an unknown key
    # is a misconfig — fail loudly naming the key rather than silently dropping it.
    model_config = ConfigDict(extra="forbid")

    extensions: dict[str, list[list[ExtensionElement]]] = Field(default_factory=dict)

    @field_validator("extensions", mode="before")
    @classmethod
    def normalize_extensions(cls, value: object) -> dict[str, list[list[ExtensionElement]]]:
        """Normalize each value to a list of combos and reject malformed input loudly.

        No silent coercion.

        A flat combo value is a single combo and is wrapped
        (``{weather: [chain]}`` -> ``{"weather": [["chain"]]}``); a list-of-combos
        value is kept as multiple combos. A combo element is an extension name or
        a ``{"name", "config"}`` mapping (author-bound config). This enforces
        SHAPE only: it does NOT check that the extension names are registered
        (``ExtensionRegistry``'s job) or that the tool is selected
        (``missing_tools``' job).
        """
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError(f"extensions must be a mapping, got {type(value).__name__}")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour

        items = cast("dict[str, object]", value)
        result: dict[str, list[list[ExtensionElement]]] = {}
        for key, combos in items.items():
            if not isinstance(combos, list):
                raise ValueError(f"extensions[{key!r}] must be a list of names or a list of combos")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
            if not combos:
                raise ValueError(f"extensions[{key!r}] must not be empty; omit the key instead of attaching nothing")

            entries = cast("list[object]", combos)
            # A combo member is a list; an extension element is a str or a
            # {"name", "config"} mapping. A flat combo mixes only elements; a
            # list-of-combos holds only lists — a mix of the two is malformed.
            all_element = all(isinstance(member, (str, dict)) for member in entries)
            all_list = all(isinstance(member, list) for member in entries)
            if all_element:
                result[key] = [_normalize_combo(key, entries)]
            elif all_list:
                result[key] = [_normalize_combo(key, combo) for combo in entries]
            else:
                raise ValueError(
                    f"extensions[{key!r}] must be a flat combo of extension elements or a list of combos, "
                    "not a mix of the two"
                )
        return result


class ToolsConfig(BaseConfig, ExtensionsConfigMixin):
    """A tools block: a ``module`` import path plus selection and extension config.

    ``connector`` is the id of the connector the block's item ships or uses: each of its tools
    receives the acting principal's connection of it, resolved at the call.
    """

    module: str
    connector: str | None = None


class AgentsConfig(BaseConfig):
    """An agents block: a ``module`` import path plus selection config.

    Agents carry no clip-on extensions, so an ``extensions`` key here is refused as
    an unknown key, like any other (``BaseConfig``'s ``extra="forbid"``).
    """

    module: str


class MCPServerOwnSettings(BaseModel):
    """The values one MCP server may set over the installation's; ``None`` leaves the installation's."""

    call_timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Seconds one call to a tool of this server may take before it fails. Empty: the installation's value."
        ),
    )
    probe_timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Seconds this server's start (connect and list its tools) may take before it is stopped and the server is "
            "marked unavailable; a call that connects afresh is cut by MCP_CLIENT_CONNECT_TIMEOUT_SECONDS, a sandboxed "
            "command server's excepted. Empty: the installation's value."
        ),
    )
    schema_max_depth: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Deepest nesting accepted in the input or output schema of this server's tools; a tool with a deeper "
            "schema is skipped. Empty: the installation's value."
        ),
    )


class TaiMCPConfig(MCPServerOwnSettings, BaseConfig, ExtensionsConfigMixin):
    """An MCP block: a transport ``config``, and in ``managed`` the connector whose connection its calls resolve.

    ``title`` is the prefix the server's tools are served under, so it is a chosen name.
    """

    config: MCPConfig
    managed: ConnectorRef | None = None

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str) -> str:
        refusal = chosen_name_refusal("manifest entry", value)
        if refusal is not None:
            raise ValueError(refusal)
        return value

    @property
    def is_managed(self) -> bool:
        """Whether this MCP block is backed by a managed connector."""
        return self.managed is not None


class ApiToolsConfig(ExtensionsConfigMixin):
    """Curates the MCP tool surface projected from the operations layer.

    A single app-owned block, so it carries no ``title`` and is deliberately NOT
    a ``BaseConfig`` subclass. ``include``/``exclude`` name the tool faces of the
    operations to project or suppress (an operation's declared tool name, else its
    own); ``expose_destructive`` gates destructive-flagged operations; the
    ``extensions`` map (from the mixin) attaches extension combos to projected
    faces by name. Unlike ``BaseConfig``, a name appearing in BOTH ``include`` and
    ``exclude`` is a loud validation error — this stricter rule is unique to this
    config and is never retrofitted onto other configs.
    """

    enabled: bool = True
    expose_destructive: bool = True
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _reject_include_exclude_overlap(self):
        overlap = sorted(set(self.include) & set(self.exclude))
        if overlap:
            raise ValueError(
                f"ApiToolsConfig: operation(s) {overlap!r} appear in both include and exclude; "
                "an entry may be in one list only"
            )
        return self


class SkillEntry(BaseModel):
    """One installed skill as the manifest lists it: the item's name, the installed spec's version, its description."""

    model_config = ConfigDict(extra="forbid")

    name: str
    version: str
    description: str


class Manifest(BaseModel):
    """The whole application manifest: tool/agent/MCP blocks, module lists, and derived maps."""

    # ``extra="forbid"``: an unknown top-level manifest key is a misconfig — fail
    # loudly naming the key rather than silently dropping it.
    # An error shows no input: a row can hold a credential, in a header or an env value.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    # Non-optional: default_factory guarantees a list; an explicit null is
    # rejected at validation instead of crashing the map build.
    tools: list[ToolsConfig] = Field(default_factory=list[ToolsConfig])
    agents: list[AgentsConfig] = Field(default_factory=list[AgentsConfig])
    mcp: list[TaiMCPConfig] = Field(default_factory=list[TaiMCPConfig])

    # Non-optional (matching tools/agents/mcp above): default_factory guarantees
    # a list and an explicit null is rejected at validation, never accepted.
    middlewares_modules: list[str] = Field(default_factory=list)
    routers_modules: list[str] = Field(default_factory=list)

    # Selects the skeleton's DEFAULT router set; ``routers_modules`` always lists
    # EXTRAS mounted on top of the selected default set:
    #   - ``"all"`` — mount the core API routers plus the Studio SPA catch-all,
    #     served last (the full browser-UI deployment).
    #   - ``"api"`` — mount the core API routers only, with no SPA serving (a
    #     headless JSON HTTP API).
    #   - ``"none"`` — mount no defaults; ``routers_modules`` lists every router
    #     explicitly (a fully manual or MCP-only surface).
    # A NORMAL serialized field (no exclude): it must survive ``model_dump`` so it
    # appears in ``live_manifest`` output.
    default_routers: Literal["all", "api", "none"] = "all"

    extensions_modules: list[str] = Field(default_factory=list)
    lifecycle_modules: list[str] = Field(default_factory=list)

    # The connectors the installed items ship, registered at boot/reload through the
    # ``tai42_app.connectors.register_connector`` facet (a connector is pure data — it
    # carries no import path). A NORMAL serialized field (no exclude): it must survive
    # ``model_dump`` so it appears in ``live_manifest`` output and rides the deep copy
    # the reload seam re-registers from.
    connectors: list[InstalledConnector] = Field(default_factory=list[InstalledConnector])

    # The installed skills, written by the installer alone. A NORMAL serialized field
    # (no exclude): it must survive ``model_dump`` so it appears in ``live_manifest`` output.
    skills: list[SkillEntry] = Field(default_factory=list[SkillEntry])

    # Modules imported at app load whose import side-effect registers webhook
    # verifiers via ``tai42_app.webhook_verifiers.register(...)`` — the dedicated
    # home for verifier plugins (generic boot imports stay in
    # ``lifecycle_modules``).
    webhook_verifier_modules: list[str] = Field(default_factory=list)

    # Modules imported at app load whose import side-effect registers channels
    # via ``tai42_app.channels.register(...)`` AND registers each channel's
    # inbound HTTP route.
    channel_modules: list[str] = Field(default_factory=list)

    backend_module: str | None = None
    storage_module: str | None = None
    monitoring_module: str | None = None
    sandbox_module: str | None = None
    static_dir: str | None = None

    # Names the installed Python packages that ship a Studio plugin. A discovery
    # list like ``routers_modules``, but naming packages rather than import paths.
    # A NORMAL serialized field (no exclude): it must survive ``model_dump`` so it
    # appears in ``live_manifest`` output for the Studio-plugin registry to read.
    studio_plugins: list[str] = Field(default_factory=list)

    # A list of tool names that is kept and shown, and keeps no tool from anyone. A
    # NORMAL serialized field (no exclude): it must survive ``model_dump`` so it
    # appears in ``live_manifest`` output.
    user_tools: set[str] = Field(default_factory=set)

    # Curates the MCP tool surface projected from the operations layer. A NORMAL
    # serialized field (no exclude): it must survive ``model_dump`` so it appears
    # in ``live_manifest`` output.
    api_tools: ApiToolsConfig = Field(default_factory=ApiToolsConfig)

    tools_list: set[str] | None = Field(default_factory=set, exclude=True)

    # Derived attachment map (tool base-name -> extension combos), unioned from
    # the ``extensions`` maps of ``tools``, ``mcp`` and ``api_tools`` after selection. The impl
    # builds it non-None in ``model_post_init``, mirroring ``tools_list``.
    tool_extensions: dict[str, list[list[ExtensionElement]]] | None = Field(default_factory=dict, exclude=True)

    tools_map: dict[str, ToolsConfig] | None = Field(default_factory=dict, exclude=True)
    agents_map: dict[str, AgentsConfig] | None = Field(default_factory=dict, exclude=True)
    mcp_map: dict[str, TaiMCPConfig] | None = Field(default_factory=dict, exclude=True)

    tools_module_title_map: dict[str, str] | None = Field(default_factory=dict, exclude=True)

    include_module_tools_map: dict[str, frozenset[str]] | None = Field(default_factory=dict, exclude=True)
    exclude_module_tools_map: dict[str, frozenset[str]] | None = Field(default_factory=dict, exclude=True)

    include_module_agents_map: dict[str, frozenset[str]] | None = Field(default_factory=dict, exclude=True)
    exclude_module_agents_map: dict[str, frozenset[str]] | None = Field(default_factory=dict, exclude=True)

    include_title_mcp_tools_map: dict[str, frozenset[str]] | None = Field(default_factory=dict, exclude=True)
    exclude_title_mcp_tools_map: dict[str, frozenset[str]] | None = Field(default_factory=dict, exclude=True)

    @model_validator(mode="after")
    def _reject_duplicate_connector_ids(self):
        """Reject two ``connectors`` entries sharing a connector ``id``.

        The reload seam registers each descriptor by id and the registry's duplicate
        guard would crash the boot — fail loudly here naming the duplicate id instead.
        """
        seen: set[str] = set()
        for entry in self.connectors:
            if entry.connector.id in seen:
                raise ValueError(
                    f"manifest: duplicate connector id {entry.connector.id!r} — each connectors[*] id must be unique"
                )
            seen.add(entry.connector.id)
        return self

    # -- Filter-predicate signatures (impl builds the maps these read) --------

    def should_include_tool(self, name: str, module: str) -> bool:
        """Whether tool ``name`` from ``module`` survives the include/exclude filter.

        Also records the decision on the matching config.
        """
        raise NotImplementedError(
            "Manifest.should_include_tool is contract-only; the impl Manifest subclass supplies the body"
        )

    def should_include_agent(self, name: str, module: str) -> bool:
        """Whether agent kind ``name`` from ``module`` survives the include/exclude filter."""
        raise NotImplementedError(
            "Manifest.should_include_agent is contract-only; the impl Manifest subclass supplies the body"
        )

    def should_include_mcp_tool(self, name: str, title: str) -> bool:
        """Whether MCP tool ``name`` under ``title`` survives the include/exclude filter."""
        raise NotImplementedError(
            "Manifest.should_include_mcp_tool is contract-only; the impl Manifest subclass supplies the body"
        )

    def replace_mcp(self, mcp: list[TaiMCPConfig]) -> None:
        """Swap the MCP rows and rebuild the derived maps (surgical reload)."""
        raise NotImplementedError("Manifest.replace_mcp is contract-only; the impl Manifest subclass supplies the body")

    @property
    def live_manifest(self) -> Manifest:
        """A deep copy whose ``tools``/``agents``/``mcp`` reflect the live config maps.

        The maps are post-filter.
        """
        raise NotImplementedError(
            "Manifest.live_manifest is contract-only; the impl Manifest subclass supplies the body"
        )

    def find_title(self, module: str) -> str:
        """Map a module path to the owning tool config's title (longest prefix)."""
        raise NotImplementedError("Manifest.find_title is contract-only; the impl Manifest subclass supplies the body")


__all__ = [
    "MCP_TRANSPORT_BY_ADDRESS",
    "AgentsConfig",
    "ApiToolsConfig",
    "BaseConfig",
    "ExtensionCombo",
    "ExtensionElement",
    "ExtensionsConfigMixin",
    "MCPConfig",
    "MCPServerOwnSettings",
    "MCPTransport",
    "Manifest",
    "SkillEntry",
    "TaiMCPConfig",
    "ToolsConfig",
    "normalize_extension_combo",
    "normalize_extension_element",
]
