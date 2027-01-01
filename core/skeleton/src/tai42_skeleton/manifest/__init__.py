"""Manifest impl behind the ``tai42_contract.manifest.Manifest`` interface.

The include/exclude filtering, derived-map building, and surgical reload logic.

The model shape, the ``*Config`` models, the model validators, and the public
predicate/query signatures are the contract (``tai42_contract.manifest``). This
module owns the logic: ``model_post_init`` plus the private ``_build_*`` /
``_should_include`` helpers that build the derived lookup maps, and the concrete
bodies of the filter predicates / ``replace_mcp`` / ``live_manifest`` /
``find_title``.
"""

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from copy import deepcopy
from typing import Literal

from pydantic import Field, ValidationInfo, field_validator
from tai42_contract.manifest import (
    AgentsConfig,
    BaseConfig,
    ExtensionElement,
    MCPConfig,
    TaiMCPConfig,
    ToolsConfig,
)
from tai42_contract.manifest import (
    Manifest as ManifestContract,
)

type Section = Literal["tools", "agents", "mcp"]
type SelectionKey = tuple[Section, str]
"""One config row: the section it stands in and its key there, a module or an MCP title."""


def union_tool_extensions(
    entry_maps: Iterable[Mapping[str, Sequence[Sequence[ExtensionElement]]]],
    api_tools_map: Mapping[str, Sequence[Sequence[ExtensionElement]]],
) -> dict[str, list[list[ExtensionElement]]]:
    """The single attachment map (tool base name -> combos) of the manifest's ``extensions`` maps.

    ``entry_maps`` are the maps of every ``tools`` entry then every ``mcp`` entry, in document
    order; ``api_tools_map`` is ``api_tools.extensions``, the home of combos whose base is a
    projected operation. The combos of a base are concatenated in that order.
    """
    tool_extensions: dict[str, list[list[ExtensionElement]]] = defaultdict(list)
    for extensions in [*entry_maps, api_tools_map]:
        for base, combos in extensions.items():
            tool_extensions[base].extend(list(combo) for combo in combos)
    return dict(tool_extensions)


def selection_admits(name: str, include: Collection[str], exclude: Collection[str]) -> bool:
    """Whether ``name`` passes an include/exclude selection.

    A non-empty ``include`` admits only its names; an empty one admits every name not in ``exclude``.
    """
    return name in include or (not include and name not in exclude)


def nearest_parent_package(module: str, candidates: Collection[str]) -> str | None:
    """The longest of ``candidates`` that is ``module`` or a parent package of it, or ``None``."""
    parts = module.split(".")
    for i in range(len(parts), 0, -1):
        prefix = ".".join(parts[:i])
        if prefix in candidates:
            return prefix
    return None


class Manifest(ManifestContract):
    """Concrete manifest: builds the derived lookup maps and runs the include/exclude filtering.

    The filtering is declared by ``tai42_contract.manifest.Manifest``.
    """

    # The contract declares the derived lookup fields as optional; this impl
    # always builds them in ``model_post_init``, so they are non-None here.
    tools_list: set[str] = Field(default_factory=set, exclude=True)
    tool_extensions: dict[str, list[list[ExtensionElement]]] = Field(default_factory=dict, exclude=True)
    tools_map: dict[str, ToolsConfig] = Field(default_factory=dict, exclude=True)
    agents_map: dict[str, AgentsConfig] = Field(default_factory=dict, exclude=True)
    mcp_map: dict[str, TaiMCPConfig] = Field(default_factory=dict, exclude=True)
    tools_module_title_map: dict[str, str] = Field(default_factory=dict, exclude=True)

    # Derived include/exclude sets per config key, frozen to match the contract's
    # ``dict[str, frozenset[str]]`` shape. Always built in ``model_post_init``,
    # so non-None here.
    include_module_tools_map: dict[str, frozenset[str]] = Field(default_factory=dict, exclude=True)
    exclude_module_tools_map: dict[str, frozenset[str]] = Field(default_factory=dict, exclude=True)
    include_module_agents_map: dict[str, frozenset[str]] = Field(default_factory=dict, exclude=True)
    exclude_module_agents_map: dict[str, frozenset[str]] = Field(default_factory=dict, exclude=True)
    include_title_mcp_tools_map: dict[str, frozenset[str]] = Field(default_factory=dict, exclude=True)
    exclude_title_mcp_tools_map: dict[str, frozenset[str]] = Field(default_factory=dict, exclude=True)

    # Resolved include/exclude decisions recorded per config row as tools/agents/
    # mcp-tools are gated. Kept OUT of the emitted config (``exclude=True``) so
    # ``live_manifest`` reports the operator's original include/exclude lists
    # rather than being polluted with every auto-resolved base name.
    resolved_includes: dict[SelectionKey, set[str]] = Field(default_factory=dict, exclude=True)
    resolved_excludes: dict[SelectionKey, set[str]] = Field(default_factory=dict, exclude=True)

    @field_validator("*", mode="before")
    @classmethod
    def _refuse_written_derived_field(cls, value: object, info: ValidationInfo) -> object:
        """Refuse a derived field the manifest writes: the build would replace what was written."""
        if info.field_name is not None and cls.model_fields[info.field_name].exclude:
            raise ValueError("derived from the manifest's own blocks, so it cannot be written")
        return value

    def model_post_init(self, _context) -> None:
        """Build the derived include/exclude, config, tool and extension lookup maps."""
        (
            self.include_module_tools_map,  # pyright: ignore[reportIncompatibleVariableOverride] - built from the ``tools`` rows, never None
            self.exclude_module_tools_map,  # pyright: ignore[reportIncompatibleVariableOverride] - built from the ``tools`` rows, never None
            self.tools_map,  # pyright: ignore[reportIncompatibleVariableOverride] - built from the ``tools`` rows, never None
        ) = self._build_map(self.tools, key="module")
        (
            self.include_module_agents_map,  # pyright: ignore[reportIncompatibleVariableOverride] - built from the ``agents`` rows, never None
            self.exclude_module_agents_map,  # pyright: ignore[reportIncompatibleVariableOverride] - built from the ``agents`` rows, never None
            self.agents_map,  # pyright: ignore[reportIncompatibleVariableOverride] - built from the ``agents`` rows, never None
        ) = self._build_map(self.agents, key="module")
        (
            self.include_title_mcp_tools_map,
            self.exclude_title_mcp_tools_map,
            self.mcp_map,
        ) = self._build_map(self.mcp, key="title")
        self._rebuild_tools_and_extensions()
        self.tools_module_title_map = {cfg.module: cfg.title for cfg in self.tools}  # pyright: ignore[reportIncompatibleVariableOverride] - built from the ``tools`` rows, never None

    def _rebuild_tools_and_extensions(self) -> None:
        # Rebuild ``tools_list`` (union of the include lists across tools + mcp)
        # and ``tool_extensions`` from scratch. Shared by ``model_post_init`` and
        # ``replace_mcp`` so the two paths cannot drift.
        self.tools_list = set()  # pyright: ignore[reportIncompatibleVariableOverride] - filled from the rows' includes, never None
        for cfg in self.tools + self.mcp:
            self.tools_list.update(cfg.include)
        self.tool_extensions = self._build_tool_extensions()  # pyright: ignore[reportIncompatibleVariableOverride] - the union built below, never None

    def _build_tool_extensions(self) -> dict[str, list[list[ExtensionElement]]]:
        # The attachment map is applied AFTER selection and independent of it, so a
        # combo over a projected op attaches exactly like a ``tools[]``-entry combo.
        return union_tool_extensions((cfg.extensions for cfg in self.tools + self.mcp), self.api_tools.extensions)

    def _build_map(
        self, configs, key: Literal["title", "module"] = "title"
    ) -> tuple[dict[str, frozenset[str]], dict[str, frozenset[str]], dict]:
        include_map: dict[str, frozenset[str]] = {}
        exclude_map: dict[str, frozenset[str]] = {}
        config_map: dict = {}
        failures: list[tuple[object, Exception]] = []

        for cfg in configs:
            try:
                k = cfg.title if key == "title" else cfg.module
                include = frozenset(cfg.include)
                exclude = frozenset(cfg.exclude)
            except Exception as exc:
                failures.append((cfg, exc))
                continue
            # A repeated module/title is ambiguous: the config map would keep only
            # the last row while its include/exclude lists still gate loading, so
            # the earlier row silently vanishes from every view. Reject it loudly.
            if k in config_map:
                raise ValueError(f"manifest: duplicate {key} {k!r} — each {key} must map to exactly one config row")
            config_map[k] = deepcopy(cfg)
            include_map[k] = include
            exclude_map[k] = exclude

        # A malformed config entry must fail the build LOUDLY, not be silently
        # omitted from the maps while the build reports success: omitting an entry
        # silently changes which tools/agents/mcp the process loads.
        if failures:
            detail = "; ".join(f"{cfg!r}: {exc}" for cfg, exc in failures)
            raise ValueError(f"manifest: failed to build map entries: {detail}") from failures[0][1]

        return include_map, exclude_map, config_map

    def _should_include(
        self,
        name: str,
        key: str,
        section: Section,
        prefix: str,
    ) -> bool:
        if section != "mcp":
            include_map_attr = f"include_{prefix}_map"
            modules_set: set[str] = set(getattr(self, include_map_attr).keys())
            try:
                key = self._find_module(key, modules_set)
            except ImportError:
                # A tool/agent registered by an explicitly-loaded plugin module —
                # the backend/storage/monitoring module or a lifecycle module named
                # directly in the manifest, not a ``tools:`` entry — has no
                # include/exclude list to filter against. The module was loaded on
                # purpose, so its registrations are always included rather than
                # aborting boot as unknown configuration.
                if self._is_plugin_module(key):
                    return True
                raise
        include_map = getattr(self, f"include_{prefix}_map")
        exclude_map = getattr(self, f"exclude_{prefix}_map")
        should_include = selection_admits(name, include_map[key], exclude_map[key])
        # Record the resolved decision off to the side, never into the emitted
        # ``cfg.include``/``cfg.exclude`` (which back ``live_manifest``).
        if should_include:
            self.resolved_includes.setdefault((section, key), set()).add(name)
        else:
            self.resolved_excludes.setdefault((section, key), set()).add(name)
        return should_include

    def should_include_tool(self, name: str, module: str) -> bool:
        """Whether tool ``name`` from ``module`` passes the manifest's include/exclude filter."""
        return self._should_include(name, module, "tools", "module_tools")

    def should_include_agent(self, name: str, module: str) -> bool:
        """Whether agent kind ``name`` from ``module`` passes the manifest's include/exclude filter."""
        return self._should_include(name, module, "agents", "module_agents")

    def should_include_mcp_tool(self, name: str, title: str) -> bool:
        """Whether MCP tool ``name`` under ``title`` passes the manifest's include/exclude filter."""
        return self._should_include(name, title, "mcp", "title_mcp_tools")

    def replace_mcp(self, mcp: list["TaiMCPConfig"]) -> None:
        """Swap the MCP rows and rebuild the derived maps.

        The surgical-reload path grafts the manifest's CURRENT MCP section
        into a running process (an MCP row added/removed after boot must be
        loadable/removable without a full re-init). ``tools_list`` is rebuilt
        from scratch; the live ToolRegistry holds its own copy, so this only
        affects the next registry built from this manifest.
        """
        # Drop stale resolved decisions keyed by any MCP title (the rows leaving
        # AND the rows arriving) before the rebuild: ``_should_include`` accumulates
        # into these dicts forever, so a narrowed include list would otherwise leave
        # old tool names recorded under the title and corrupt extension ownership.
        # Fresh ``should_include_mcp_tool`` calls during rebind repopulate them.
        for title in {cfg.title for cfg in self.mcp} | {cfg.title for cfg in mcp}:
            self.resolved_includes.pop(("mcp", title), None)
            self.resolved_excludes.pop(("mcp", title), None)
        self.mcp = list(mcp)
        (
            self.include_title_mcp_tools_map,  # pyright: ignore[reportIncompatibleVariableOverride] - built from the ``mcp`` rows, never None
            self.exclude_title_mcp_tools_map,  # pyright: ignore[reportIncompatibleVariableOverride] - built from the ``mcp`` rows, never None
            self.mcp_map,  # pyright: ignore[reportIncompatibleVariableOverride] - built from the ``mcp`` rows, never None
        ) = self._build_map(self.mcp, key="title")
        self._rebuild_tools_and_extensions()

    @property
    def live_manifest(self) -> "Manifest":
        """A copy whose tools/agents/mcp lists reflect the resolved (deduplicated) config rows."""
        manifest = deepcopy(self)
        manifest.tools = list(self.tools_map.values())
        manifest.agents = list(self.agents_map.values())
        manifest.mcp = list(self.mcp_map.values())
        return manifest

    def find_title(self, module: str) -> str:
        """The tool title configured for ``module`` (nearest parent-package match), or ``module`` itself."""
        row = self._tools_row_of(module)
        return module if row is None else row.title

    def connector_of_module(self, module: str) -> str | None:
        """The connector the ``tools`` row of ``module`` (nearest parent-package match) names, or ``None``."""
        row = self._tools_row_of(module)
        return None if row is None else row.connector

    def _tools_row_of(self, module: str) -> ToolsConfig | None:
        key = nearest_parent_package(module, self.tools_map)
        return None if key is None else self.tools_map[key]

    @property
    def plugin_modules(self) -> list[str]:
        """The explicitly-loaded plugin modules the manifest names directly, rather than in a ``tools:`` entry.

        The backend/sandbox/storage/monitoring modules and the lifecycle modules. The tools/agents they
        register are always included — they carry no include/exclude list.
        """
        slots = (self.backend_module, self.sandbox_module, self.storage_module, self.monitoring_module)
        return [module for module in (*slots, *self.lifecycle_modules) if module]

    def _is_plugin_module(self, module: str) -> bool:
        """Whether ``module`` belongs to one of :attr:`plugin_modules`."""
        return any(module == root or module.startswith(f"{root}.") for root in self.plugin_modules)

    @staticmethod
    def _find_module(current_module: str, modules: set[str]) -> str:
        found = nearest_parent_package(current_module, modules)
        if found is None:
            raise ImportError(f"module {current_module} not found in manifest.")
        return found


__all__ = [
    "AgentsConfig",
    "BaseConfig",
    "MCPConfig",
    "Manifest",
    "TaiMCPConfig",
    "ToolsConfig",
    "nearest_parent_package",
    "union_tool_extensions",
]
