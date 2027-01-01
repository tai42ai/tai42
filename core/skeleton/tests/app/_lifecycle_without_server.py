"""A lifecycle mixin concrete enough for its hook and dispatch logic: no server, no config manager."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

from tai42_skeleton.app.lifecycle.mixin import TaiMCPLifecycleMixin


class LifecycleWithoutServer(TaiMCPLifecycleMixin):
    """The lifecycle mixin with a preset manager whose base reconcile does nothing."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.preset_manager = cast("Any", SimpleNamespace(reconcile_bases=AsyncMock()))

    def _mcp_tools(self, config: Any, tools: Any) -> None:  # pragma: no cover - required; unused without a server
        raise AssertionError("no tool is bound without a server")
