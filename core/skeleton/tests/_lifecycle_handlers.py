"""Keep the process's own lifecycle handlers a test registers out of every later test."""

from __future__ import annotations

import pytest

from tai42_skeleton.app.lifecycle.handler_table import HandlerTable
from tai42_skeleton.app.server import TaiMCP


def keep_lifecycle_handlers(app: TaiMCP, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bring every handler registry of ``app`` back, as it stands now, when ``monkeypatch`` is undone.

    A :class:`HandlerTable` stays in place, so it still answers each generation's handlers, and its
    process's own handlers come back.
    """
    for name, registry in list(vars(app).items()):
        if not name.endswith("_handlers"):
            continue
        if isinstance(registry, HandlerTable):
            monkeypatch.setattr(registry, "_own", dict(registry._own))
        elif isinstance(registry, dict):
            monkeypatch.setattr(app, name, dict(registry))
