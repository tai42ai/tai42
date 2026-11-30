"""Shared network-free doubles and config factory for the lifecycle-mixin tests."""

from __future__ import annotations

from typing import Any, ClassVar, cast

from tai42_contract.manifest import MCPConfig, TaiMCPConfig

from tai42_skeleton.app.clients import ClientsFacet
from tai42_skeleton.app.lifecycle import TaiMCPLifecycleMixin
from tai42_skeleton.app.server import ServingCore
from tai42_skeleton.manifest import Manifest


class _FakeMcpTool:
    description = "ping"
    inputSchema: ClassVar[dict] = {"type": "object", "properties": {}}
    outputSchema: ClassVar[dict] = {}
    title = None
    annotations = None
    icons = None

    def __init__(self, name: str = "ping") -> None:
        self.name = name


class _NoManifestConfig:
    """Embedded/test runtime with no external manifest file or env store: ``read_manifest``
    raises ``FileNotFoundError`` so ``_refresh_manifest_mcp`` keeps its in-memory
    rows, and ``read_env`` raises it so the boot audit sees an empty store."""

    def read_manifest(self):
        raise FileNotFoundError("no external manifest")

    def read_env(self):
        raise FileNotFoundError("no stored env")


class _EnvConfig:
    """A config manager whose stored env is one key, so a reload reports ``env_keys`` of 1."""

    def read_env(self) -> dict[str, str]:
        return {"A": "1"}


class _StubPresetManager:
    """A no-op preset manager: the network-free ``_Mixin`` binds no presets, so the
    post-reload/deregister reconciliation has nothing to do. Records the calls so a
    test can assert the reconciliation ran."""

    def __init__(self) -> None:
        self.reconciled: list[set[str]] = []

    async def reconcile_bases(self, affected_bases: set[str]) -> None:
        self.reconciled.append(set(affected_bases))

    async def stored_preset_names(self) -> frozenset[str]:
        return frozenset()

    def preset_origin(self, _name: str) -> str | None:
        """No bound tool derives from a preset: the network-free mixin binds none."""
        return None

    def is_registered(self, _name: str) -> bool:
        """No preset is registered."""
        return False


class _Mixin(TaiMCPLifecycleMixin):
    """A concrete-enough mixin: ``_mcp_tools`` records the bound tool names and the listing
    they were bound from without a real server."""

    def __init__(self):
        super().__init__()
        self._config_manager = _NoManifestConfig()  # pyright: ignore[reportAttributeAccessIssue]
        self.preset_manager = cast("Any", _StubPresetManager())
        # A minimal serving core so the per-epoch forwarding reads (``_fast_mcp`` &c)
        # resolve without a full ``TaiMCP``; the network-free tests only touch its
        # FastMCP surface.
        self._scaffold_core = ServingCore(cast("Any", self), args=(), auth=None, kwargs={"name": "mixin-under-test"})

    def _build_serving_core(self) -> ServingCore:
        return ServingCore(cast("Any", self), args=(), auth=None, kwargs={"name": "mixin-under-test"})

    def _mcp_tools(self, config, tools, preset_names):
        self._mcp_bound_tools[config.title] = {f"{config.title}_t"}
        self._mcp_listed_tools[config.title] = list(tools)


def _cfg(title="svc"):
    return TaiMCPConfig(title=title, include=[], config=MCPConfig(type="http", url="http://x/mcp"))


def _failed_row(category: str = "error", message: str = "", http_status: int | None = None) -> dict[str, Any]:
    """A failed-MCP record as ``_record_failed_mcp`` writes it, for seeding ``_failed_mcps``."""
    return {"status": "unavailable", "category": category, "message": message, "http_status": http_status}


def _mixin(*entries: TaiMCPConfig) -> _Mixin:
    """A lifecycle mixin with a real clients facet and a manifest of ``entries``."""
    m = _Mixin()
    m.clients = ClientsFacet()
    m._manifest = Manifest.model_validate({"mcp": [e.model_dump() for e in entries]})
    return m
