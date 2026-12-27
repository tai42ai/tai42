"""Router test wiring."""

from __future__ import annotations

import pytest

from tai42_skeleton.app import instance
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.webhooks.registry import WebhookVerifierRegistry


@pytest.fixture
def emit(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every ``emit_list_changed`` kind the process app fires."""
    calls: list[str] = []

    async def spy(kind: str) -> None:
        calls.append(kind)

    monkeypatch.setattr(instance.app, "emit_list_changed", spy)
    return calls


@pytest.fixture
def verifier_registry(process_app_bound: TaiMCP, monkeypatch: pytest.MonkeyPatch) -> WebhookVerifierRegistry:
    """An empty verifier registry the bound process app resolves from for the test; its own one returns after it."""
    registry = WebhookVerifierRegistry()
    monkeypatch.setattr(process_app_bound._serving_core, "_webhook_verifier_registry", registry)
    return registry
