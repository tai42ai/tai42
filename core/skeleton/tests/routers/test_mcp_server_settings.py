"""The MCP server settings door over HTTP: the body it accepts and the keys it writes."""

from __future__ import annotations

from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.routing import Route
from starlette.testclient import TestClient

from tai42_skeleton.app import instance
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.middleware.writer_exit import WriterExitMiddleware
from tai42_skeleton.routers import manifest as router

from .._fakes.bus import FakeBus
from .._worker_bus import enable_bus
from ..config.fake_pipeline import FakeConfigStore, FakeReloadAdmin, _service

_ENTRY = {"title": "acme", "config": {"type": "http", "url": "https://example.com/mcp"}, "probe_timeout_seconds": 9}
_PATH = "/api/mcp-config/entries/acme/settings"


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeConfigStore:
    store = FakeConfigStore(manifest={"mcp": [dict(_ENTRY)]})
    bus = FakeBus(origin="serve-test")
    enable_bus(monkeypatch)
    monkeypatch.setattr(instance.app, "_bus", bus)
    pipeline = classmethod(lambda cls: _service(store, admin=FakeReloadAdmin(), bus=bus)[0])
    monkeypatch.setattr(ConfigService, "from_app", pipeline)
    return store


@pytest.fixture
def client() -> TestClient:
    return TestClient(
        Starlette(
            routes=[
                Route("/api/mcp-config/entries/{title}/settings", router.set_mcp_server_settings, methods=["PUT"]),
            ],
            middleware=[Middleware(WriterExitMiddleware)],
        )
    )


def test_the_settings_write_is_whole(store: FakeConfigStore, client: TestClient) -> None:
    response = client.put(_PATH, json={"call_timeout_seconds": 600, "schema_max_depth": None})

    assert response.status_code == 200
    kept = {key: value for key, value in _ENTRY.items() if key != "probe_timeout_seconds"}
    assert store.manifest["mcp"] == [{**kept, "call_timeout_seconds": 600}]


def test_an_unknown_title_is_404(store: FakeConfigStore, client: TestClient) -> None:
    response = client.put("/api/mcp-config/entries/ghost/settings", json={"schema_max_depth": 8})

    assert response.status_code == 404
    assert response.json()["error"] == "unknown mcp entry title: 'ghost'"
    assert store.persisted == []


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"call_timeout_seconds": 0}, id="zero"),
        pytest.param({"schema_max_depth": 1.5}, id="not-an-integer"),
        pytest.param({"call_timeout": 600}, id="unknown-key"),
    ],
)
def test_a_malformed_body_is_refused_with_422(store: FakeConfigStore, client: TestClient, body: dict[str, Any]) -> None:
    response = client.put(_PATH, json=body)

    assert response.status_code == 422
    assert store.persisted == []
