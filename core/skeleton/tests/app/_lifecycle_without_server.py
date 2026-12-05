"""A lifecycle mixin concrete enough for its hook and dispatch logic: no server, no config manager."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

from tai42_skeleton.app.lifecycle import TaiMCPLifecycleMixin


class LifecycleWithoutServer(TaiMCPLifecycleMixin):
    """The lifecycle mixin with a preset manager whose base reconcile does nothing."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.preset_manager = cast("Any", SimpleNamespace(reconcile_bases=AsyncMock()))

    def _mcp_tools(  # pragma: no cover - the mixin requires it; no tool is bound without a server
        self, config: Any, tools: Any, preset_names: frozenset[str]
    ) -> None:
        raise AssertionError("no tool is bound without a server")
