"""The stored config a boot or a reload of the process app reads, pointed at a test's values."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_skeleton.app.instance import app


def stub_stored_config(monkeypatch: pytest.MonkeyPatch, *, manifest: dict[str, Any], env: dict[str, str]) -> None:
    """Point the process app's stored manifest and stored env reads at ``manifest`` and ``env``."""
    monkeypatch.setattr(app.config.config_manager, "read_manifest", lambda: manifest)
    monkeypatch.setattr(app.config.config_manager, "read_env", lambda: env)
