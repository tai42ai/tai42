"""The config service served over an in-memory store, its env the settings stored and not yet applied."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tai42_skeleton.config.service.service import ConfigService

if TYPE_CHECKING:
    from tests.config.fake_pipeline import FakeConfigStore


def serve_stored_settings(monkeypatch: pytest.MonkeyPatch, env: dict[str, str] | None = None) -> FakeConfigStore:
    """Make ``ConfigService.from_app`` a service over a store holding ``env``; returns the store, mutable."""
    from tests.config.fake_pipeline import FakeConfigStore, _service

    store = FakeConfigStore(manifest={"mcp": []}, env={} if env is None else env)
    service, _admin, _bus = _service(store)
    monkeypatch.setattr(ConfigService, "from_app", classmethod(lambda _cls: service))
    return store


__all__ = ["serve_stored_settings"]
