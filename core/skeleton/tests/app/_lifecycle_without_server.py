"""A lifecycle mixin concrete enough for its hook and dispatch logic: no server, no config manager."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

from tai42_skeleton.app.lifecycle.mixin import TaiMCPLifecycleMixin


class LifecycleWithoutServer(TaiMCPLifecycleMixin):
    """The lifecycle mixin with a preset manager whose base reconcile does nothing."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._presets = Mock(spec_set=["reconcile_bases"], reconcile_bases=AsyncMock())

    @property
    def preset_manager(self) -> Mock:
        return self._presets

    def _mcp_tools(self, config: Any, tools: Any) -> None:  # pragma: no cover - required; unused without a server
        raise AssertionError("no tool is bound without a server")
