"""The process app a test binds, enters and records an auth provider on."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import pytest
from tai42_contract.app import tai42_app

from tai42_skeleton.app import instance
from tai42_skeleton.app.instance import build_app
from tai42_skeleton.manifest import Manifest

from ._coroutine_running import run_within


def bind_app_with_empty_manifest(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Build the process app, bind it to ``tai42_app`` and give it an empty live manifest, as a started app reads it."""
    app = build_app()
    tai42_app.bind(app)
    monkeypatch.setattr(app, "_manifest", Manifest.model_validate({}), raising=False)
    return app


def run_in_app_context(manifest: Mapping[str, Any], body: Callable[[], Awaitable[None]]) -> None:
    """Run ``body`` inside the process app's context entered on ``manifest``."""
    run_within(instance.app.app_context(Manifest.model_validate(manifest)), body)


def record_active_auth_provider(name: str, provider: Any) -> None:
    """Record ``provider`` under ``name`` on the serving core, as an epoch build's probe does."""
    instance.app._serving_core.active_auth_providers[name] = provider
