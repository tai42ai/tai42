"""``custom_route`` enforces a declared ``reload_gated``: the served handler and the returned one are both gated."""

from __future__ import annotations

import pytest
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from tai42_contract.app import DeclaredRouteMetadata

from tai42_skeleton.app import http as app_http
from tai42_skeleton.app.reload_gate import REJECT_MESSAGE

from .._http_requests import http_request
from .._http_responses import response_json
from ._synthetic_route import register_synthetic_route, reload_gate_reading


async def _synthetic(request: Request) -> Response:
    """A synthetic door."""
    return PlainTextResponse("ran")


def _register(monkeypatch: pytest.MonkeyPatch, *, reload_gated: bool):
    declared = DeclaredRouteMetadata(reload_gated=reload_gated, reads_body=False, error_statuses=(), success_status=200)
    return register_synthetic_route(
        monkeypatch, _synthetic, path="/api/synthetic/run", summary="Synthetic run", declared=declared
    )


def _request() -> Request:
    return http_request("POST", "/api/synthetic/run")


async def test_a_reload_gated_route_is_refused_while_reloading(monkeypatch: pytest.MonkeyPatch) -> None:
    registry, fast, returned = _register(monkeypatch, reload_gated=True)
    monkeypatch.setattr(app_http, "reload_gate", reload_gate_reading(reloading=True))
    (served,) = fast.served
    # The served handler AND the module-level name are the wrapper.
    assert served is returned
    for handler in (served, returned):
        response = await handler(_request())
        assert response.status_code == 503
        assert response_json(response) == {"error": REJECT_MESSAGE, "reloading": True}
    # The registry describes the undecorated handler.
    (meta,) = registry.routes()
    assert meta.description == "A synthetic door."


async def test_a_reload_gated_route_runs_when_the_gate_is_free(monkeypatch: pytest.MonkeyPatch) -> None:
    _registry, _fast, returned = _register(monkeypatch, reload_gated=True)
    monkeypatch.setattr(app_http, "reload_gate", reload_gate_reading(reloading=False))
    response = await returned(_request())
    assert bytes(response.body) == b"ran"


async def test_an_ungated_route_is_served_as_written(monkeypatch: pytest.MonkeyPatch) -> None:
    _registry, fast, returned = _register(monkeypatch, reload_gated=False)
    monkeypatch.setattr(app_http, "reload_gate", reload_gate_reading(reloading=True))
    assert fast.served == [_synthetic]
    assert returned is _synthetic
    assert bytes((await returned(_request())).body) == b"ran"
