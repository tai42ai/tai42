"""The platform's body cap is the one limit on every MCP transport it serves.

A message larger than the MCP SDK's own default (4 MiB) and within ``TAI_BODY_LIMIT_MAX_BODY_BYTES``
is served; one past the setting is refused with the platform's text, naming the setting. Assembly
raises, naming the fact, when the app does not hold the transport the cap is lifted on.
"""

from __future__ import annotations

from typing import Any, cast

import httpx
import pytest
from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.server.http import create_sse_app
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import Receive, Scope, Send
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app.instance import app
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.app.sub_mcp_app import SubMcpAppRouter
from tai42_skeleton.app.transport_stream import lift_sse_body_cap, lift_streamable_http_body_cap
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.sub_mcp import store as store_mod
from tai42_skeleton.sub_mcp.store import InMemorySubMcpStore

from .._fakes.access_control_gate import set_access_control

_MIB = 1024 * 1024
_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
_UNKNOWN_SESSION = "/messages/?session_id=00000000000000000000000000000000"
_REFUSED = f"request body exceeds TAI_BODY_LIMIT_MAX_BODY_BYTES ({10 * _MIB} bytes)"


def _initialize(size: int) -> dict[str, Any]:
    """An ``initialize`` request whose body is a little over ``size`` bytes."""
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "x" * size},
        },
    }


@pytest.fixture(autouse=True)
def _open_door(monkeypatch: pytest.MonkeyPatch) -> None:
    set_access_control(monkeypatch, enable=False)
    monkeypatch.setattr(store_mod, "_IN_MEMORY_STORE", InMemorySubMcpStore())


def _server() -> TaiMCP:
    return TaiMCP(name="body-cap-probe", version="1")


# A transport's served answer to a well-formed message: a streamable-HTTP ``initialize`` is
# answered; an SSE message names a session nobody opened, which only the transport behind the cap says.
_MAIN = [
    pytest.param(lambda server: server.http_app(), "/mcp", 200, id="streamable-http"),
    pytest.param(lambda server: server.http_app(transport="sse"), _UNKNOWN_SESSION, 404, id="http_app-sse"),
    pytest.param(lambda server: server.sse_app(), _UNKNOWN_SESSION, 404, id="sse_app"),
]


@pytest.mark.parametrize(("build", "path", "served"), _MAIN)
def test_the_main_app_serves_a_message_up_to_the_setting(build: Any, path: str, served: int) -> None:
    with TestClient(build(_server())) as client:
        within = client.post(path, json=_initialize(5 * _MIB), headers=_HEADERS)
        over = client.post(path, json=_initialize(11 * _MIB), headers=_HEADERS)
    assert within.status_code == served, within.text
    assert (over.status_code, over.json()) == (413, {"error": _REFUSED})


def test_a_raised_setting_is_followed_by_an_app_already_serving(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(_server().http_app()) as client:
        assert client.post("/mcp", json=_initialize(11 * _MIB), headers=_HEADERS).status_code == 413
        monkeypatch.setenv("TAI_BODY_LIMIT_MAX_BODY_BYTES", str(12 * _MIB))
        reset_all_settings()
        assert client.post("/mcp", json=_initialize(11 * _MIB), headers=_HEADERS).status_code == 200


@pytest.mark.parametrize(
    ("transport", "path", "served"),
    [("http", "/", 200), ("sse", _UNKNOWN_SESSION, 404)],
)
async def test_a_sub_mcp_app_serves_a_message_up_to_the_setting(transport: str, path: str, served: int) -> None:
    async with app.app_context(Manifest.model_validate({})):
        router = cast("SubMcpAppRouter", app.sub_app.mcp_sub_app_router)
        async with router.lifespan(cast("Starlette", None)):
            await router.register_sub_mcp_app("svc", [], transport=transport)
            built = await router._get_or_build_app("svc")
            assert built is not None
            asgi = httpx.ASGITransport(app=cast("Any", built.asgi_app))
            async with httpx.AsyncClient(transport=asgi, base_url="http://svc") as client:
                within = await client.post(path, json=_initialize(5 * _MIB), headers=_HEADERS)
                over = await client.post(path, json=_initialize(11 * _MIB), headers=_HEADERS)
    assert within.status_code == served, within.text
    assert (over.status_code, over.json()) == (413, {"error": _REFUSED})


def test_the_cap_is_lifted_behind_fastmcps_auth_wrapper() -> None:
    server = FastMCP("p", auth=StaticTokenVerifier(tokens={"t": {"client_id": "c", "scopes": []}}))
    headers = {**_HEADERS, "Authorization": "Bearer t"}
    streamable = server.http_app(path="/mcp")
    lift_streamable_http_body_cap(streamable)
    with TestClient(streamable) as client:
        assert client.post("/mcp", json=_initialize(5 * _MIB), headers=headers).status_code == 200
    sse = create_sse_app(server, message_path="/messages/", sse_path="/sse", auth=server.auth)
    lift_sse_body_cap(sse, "/messages/")
    with TestClient(sse) as client:
        assert client.post(_UNKNOWN_SESSION, json=_initialize(5 * _MIB), headers=headers).status_code == 404


def test_assembly_raises_when_no_route_serves_the_streamable_transport() -> None:
    async def _other(scope: Scope, receive: Receive, send: Send) -> None:
        return None

    with pytest.raises(RuntimeError, match="no route served by fastmcp's StreamableHTTPASGIApp"):
        lift_streamable_http_body_cap(Starlette(routes=[Route("/mcp", endpoint=_other)]))


def test_startup_raises_when_the_streamable_transport_holds_no_body_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp.server import streamable_http_manager

    class _Uncapped:
        def __init__(self, app: Any, max_body_size: int) -> None:
            self.app = app

    monkeypatch.setattr(streamable_http_manager, "RequestBodyLimitMiddleware", _Uncapped)
    streamable = FastMCP("p").http_app(path="/mcp")
    lift_streamable_http_body_cap(streamable)
    refused = pytest.RaisesGroup(pytest.RaisesExc(RuntimeError, match="body cap"), flatten_subgroups=True)
    with refused, TestClient(streamable):
        pass


def test_assembly_raises_when_the_sse_transport_holds_no_body_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp.server import sse as sdk_sse

    class _Uncapped:
        def __init__(self, app: Any, max_body_size: int) -> None:
            self.app = app

    monkeypatch.setattr(sdk_sse, "RequestBodyLimitMiddleware", _Uncapped)
    app = create_sse_app(FastMCP("p"), message_path="/messages/", sse_path="/sse")
    with pytest.raises(RuntimeError, match="body cap"):
        lift_sse_body_cap(app, "/messages/")
