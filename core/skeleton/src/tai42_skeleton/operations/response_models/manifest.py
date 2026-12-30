"""Response models for the manifest operations: the preserved manifest view and the MCP env, status and tool reads."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, RootModel
from tai42_contract.manifest import ExtensionElement, MCPServerOwnSettings


class ManifestExtensionMap(BaseModel):
    """One ``tools`` or ``mcp`` entry's ``extensions`` map, keyed by the entry's ``title``.

    ``extensions`` maps a tool base-name to its list of combos in the contract's normalized shape; a combo element
    is an extension name or a ``{"name", "config"}`` mapping whose config values keep their ``!ENV`` markers.
    """

    title: str
    extensions: dict[str, list[list[ExtensionElement]]]


class ManifestExtensionSettings(BaseModel):
    """The extension settings the PRESERVED manifest declares, ``!ENV`` markers intact.

    ``tools`` and ``mcp`` list only the entries that carry a non-empty ``extensions`` map, in document order;
    ``api_tools`` is the ``api_tools.extensions`` map.
    """

    extensions_modules: list[str]
    backend_module: str | None
    tools: list[ManifestExtensionMap]
    mcp: list[ManifestExtensionMap]
    api_tools: dict[str, list[list[ExtensionElement]]]


class PreservedManifestView(BaseModel):
    """The PRESERVED persisted manifest's MCP section, user tools and extension settings.

    The ``mcp`` entries carry their raw ``!ENV ${KEY}`` markers intact (unresolved config entries, NOT a
    resolved ``TaiMCPConfig``), and so do the extension settings, so no secret value ever leaves on the wire.
    """

    mcp: list[dict[str, Any]]
    user_tools: list[str]
    extension_settings: ManifestExtensionSettings


class McpEnvRef(BaseModel):
    """One ``!ENV ${VAR[:default]}`` marker ref carried by the manifest's MCP section — NAMES and BOOLEANS only.

    ``pointer`` is the marker leaf's json-pointer; ``set`` is whether the var is present in the effective
    environment.
    """

    var: str
    pointer: str
    has_default: bool
    set: bool


class McpEnvRefList(RootModel[list[McpEnvRef]]):
    """The manifest MCP section's ``!ENV`` marker refs, in document order."""


class FailedMcp(BaseModel):
    """An MCP server skipped by the viability check — title, coarse status, and credential-free failure detail.

    ``category`` is the coarse, credential-free cause (``auth`` for a 401/403, ``unreachable`` for
    a transport error or a start that outran the start budget,
    ``starting`` for a start still in progress when the caller stopped waiting (it binds on
    completion), ``error`` otherwise); ``message``
    is the redacted exception message (URL-embedded credentials stripped); ``http_status``
    is the HTTP status the failure carried, or ``null`` for a pure transport failure.
    """

    title: str
    status: str
    category: str
    message: str
    http_status: int | None


class McpHealth(BaseModel):
    """One MCP server's passive dispatch health.

    ``last_error`` carries a ``{type, message, at}`` block when a failure has been recorded, else ``null``;
    ``last_success`` / ``failing_since`` are ISO-8601 timestamps or ``null``.
    """

    last_success: str | None
    last_error: dict[str, str] | None
    consecutive_failures: int
    failing_since: str | None


class McpSkippedTool(BaseModel):
    """One tool an MCP server's bind skipped, under its served name.

    ``reason`` is ``unusable_schema`` where its input schema cannot be adapted, else the text that refuses its name.
    """

    name: str
    reason: str


class McpCustomConnector(BaseModel):
    """The custom connector an MCP server is of: its display name and its owner's."""

    display_name: str
    owner_display_name: str


class McpStatusSnapshot(BaseModel):
    """The live MCP-binding snapshot.

    ``bound`` maps each server title to its bound tool names, ``failed`` lists the skipped servers,
    ``skipped`` maps each title whose bind skipped a tool to the tools it skipped,
    ``health`` maps every bound and failed title to its dispatch-health block, and
    ``custom_connectors`` maps each title of a custom connector's server to that connector's names.
    """

    bound: dict[str, list[str]]
    failed: list[FailedMcp]
    skipped: dict[str, list[McpSkippedTool]]
    health: dict[str, McpHealth]
    custom_connectors: dict[str, McpCustomConnector]


class McpAdvertisedTool(BaseModel):
    """One tool an MCP server advertised at its bind on the answering worker.

    ``name`` is its served name and ``title``/``description`` the server's; ``selected`` says whether the
    entry's selection admits it, ``bound`` whether the live binding carries it, and ``unbound_reason`` why a
    selected tool is not bound (``None`` otherwise): its input schema cannot be adapted (``unusable_schema``),
    its served name is too long (``name_too_long``), or it is not bound for any other cause
    (``pending_bind``): a bind is in progress, the entry was re-read after the server's bind and the
    server's next reload binds it, or its name is taken.
    """

    name: str
    title: str | None
    description: str | None
    selected: bool
    bound: bool
    unbound_reason: Literal["unusable_schema", "name_too_long", "pending_bind"] | None


class McpAdvertisedTools(MCPServerOwnSettings):
    """A server's advertised tools with the entry's stored selection lists and its own settings.

    ``display_name`` and ``owner_display_name`` are a custom connector's and its owner's, ``None`` for any
    other server.
    ``unadvertised`` holds the names of the set list (``include`` when non-empty, else ``exclude``) that the
    server no longer advertises.
    """

    title: str
    display_name: str | None
    owner_display_name: str | None
    include: list[str]
    exclude: list[str]
    tools: list[McpAdvertisedTool]
    unadvertised: list[str]
