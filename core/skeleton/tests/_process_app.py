"""The process app a test enters and records an auth provider on."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest

from ._coroutine_running import run_within


def run_in_app_context(manifest: Mapping[str, Any], body: Callable[[], Awaitable[None]]) -> None:
    """Run ``body`` inside the process app's context entered on ``manifest``."""
    run_within(instance.app.app_context(Manifest.model_validate(manifest)), body)


def record_active_auth_provider(name: str, provider: Any) -> None:
    """Record ``provider`` under ``name`` on the serving core, as an epoch build's probe does."""
    instance.app._serving_core.active_auth_providers[name] = provider


@contextmanager
def sole_active_auth_providers(providers: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """The serving core's recorded auth providers, ``providers`` alone inside the block and restored after it."""
    recorded = instance.app._serving_core.active_auth_providers
    saved = dict(recorded)
    recorded.clear()
    recorded.update(providers)
    try:
        yield recorded
    finally:
        recorded.clear()
        recorded.update(saved)
