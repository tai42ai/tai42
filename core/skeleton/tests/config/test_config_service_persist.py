"""Unit oracles for the two stages of a manifest write through
:class:`~tai42_skeleton.config.service.service.ConfigService`: ``persist_change`` (the write stage) and
``converge`` (the live convergence of a persisted change), which ``apply_change`` composes.

Each test drives the service against a fake config store, a fake reload admin and a recording
worker bus, asserting the write stage builds and persists and broadcasts nothing, and the convergence builds
nothing and broadcasts the persisted change once.
"""

from __future__ import annotations

from typing import Any

import pytest

from tai42_skeleton.app.bus.models import LocalApplyResult, OpOutcome
from tai42_skeleton.config.service.results import BroadcastStart, BuiltGeneration, PersistedChange

from .._worker_bus import enable_bus
from .fake_pipeline import FakeConfigStore, _service


def _add_server(document: dict[str, Any]) -> None:
    document["mcp"] = [*document.get("mcp", []), {"title": "srv", "config": {"url": "http://x"}}]


async def test_persist_change_builds_and_persists_the_mutation_and_broadcasts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    service, admin, bus = _service(store)

    persisted = await service.persist_change(_add_server)

    assert persisted.document == {"mcp": [{"title": "srv", "config": {"url": "http://x"}}]}
    assert persisted.built.result == {"status": "ok", "env_keys": 0, "awaiting_respawn": []}
    assert persisted.built.local == LocalApplyResult(outcome=OpOutcome.applied, payload=persisted.built.result)
    assert persisted.span_release_error is None
    assert store.persisted == [{"mcp": [{"title": "srv", "config": {"url": "http://x"}}]}]
    assert admin.calls == 1
    assert bus.publish_calls == []


async def test_converge_builds_nothing_and_broadcasts_the_persisted_change_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    service, admin, bus = _service(store)
    result = {"status": "ok", "env_keys": 0, "awaiting_respawn": []}
    local = LocalApplyResult(outcome=OpOutcome.applied, payload=result)
    persisted = PersistedChange(
        document={"mcp": []},
        built=BuiltGeneration(result, local, BroadcastStart(bus.member_identity, None, {})),
        span_release_error="the store's write span: OSError: the span stayed held",
    )

    applied = await service.converge(persisted)

    assert store.persisted == []
    assert admin.calls == 0
    assert bus.publish_calls == [({"op": "reload_config"}, None, local)]
    assert (applied.document, applied.local) == ({"mcp": []}, result)
    assert applied.span_release_error == "the store's write span: OSError: the span stayed held"
