"""The tool-run modules wired to a test's own Redis client context, settings and clock."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest

from tai42_skeleton.routers.tool_runs_settings import ToolRunsSettings


def wire_tool_runs(
    monkeypatch: pytest.MonkeyPatch,
    *,
    client_ctx: Callable[..., Any] | None = None,
    settings: ToolRunsSettings | None = None,
    now: Callable[[], datetime] | None = None,
) -> None:
    """Patch each given collaborator in every tool-run module that reads it; the others stay as they are."""
    # Imported at the call: the supervisor module registers its shutdown handler on the app bound then.
    from tai42_skeleton.operations.tool_runs import doors, reconcile, supervisor

    if client_ctx is not None:
        for module in (doors, supervisor):
            monkeypatch.setattr(module, "client_ctx", client_ctx)
    if settings is not None:
        for module in (doors, reconcile, supervisor):
            monkeypatch.setattr(module, "tool_runs_settings", lambda: settings)
    if now is not None:
        for module in (reconcile, supervisor):
            monkeypatch.setattr(module, "_now", now)
