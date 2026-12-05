"""A served boot refuses an unauthenticated caller on every MCP transport and under the sub-MCP mount.

The assembled app (``create_app``) runs under uvicorn on a loopback port with the real
access-control stack and no Studio routes (``default_routers: "none"``). The serving app
records the MCP transports and the sub-MCP mount after the startup audits built the
access-control route index, so these paths are recognised only if the index follows those
records. A request that carries no credential must be refused 401 by the outer guard; an
administrator's session on the same path is admitted.
"""

from __future__ import annotations

import pytest

from tai42_skeleton.app.instance import app

from ._served_app import (
    ADMIN_KEY,
    IGNORE_UNCLOSED_SSE_READER,
    INITIALIZE_BODY,
    MCP_POST_HEADERS,
    TOOL_NAME,
    ResponseLog,
    bearer,
    manifest,
    raw_request,
    served,
    served_process,
    sse_session_tools,
    streamable_session_tools,
)

pytestmark = [
    pytest.mark.usefixtures(served_process.__name__),
    IGNORE_UNCLOSED_SSE_READER,
]

# The outer guard's refusal of a request that carries no credential.
AUTHENTICATION_REQUIRED = b'{"error":"Authentication required"}'


SSE_HEADERS = {"Accept": "text/event-stream"}
SUB_MCP_SLUG = "app-svc"


@pytest.mark.parametrize("stateless_http", [False, True], ids=["stateful", "stateless"])
async def test_an_unauthenticated_post_to_the_streamable_endpoint_is_refused_401(
    stateless_http: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with served(monkeypatch, manifest("none"), stateless_http=stateless_http) as server:
        status, _headers, payload = await raw_request(
            server.origin, "POST", "/mcp", body=INITIALIZE_BODY, headers=MCP_POST_HEADERS
        )
    assert (status, payload) == (401, AUTHENTICATION_REQUIRED)


@pytest.mark.parametrize("stateless_http", [False, True], ids=["stateful", "stateless"])
async def test_an_administrator_session_on_the_streamable_endpoint_is_admitted(
    stateless_http: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with served(monkeypatch, manifest("none"), stateless_http=stateless_http) as server:
        tools = await streamable_session_tools(f"{server.base_url}/mcp", bearer(ADMIN_KEY), ResponseLog())
    assert TOOL_NAME in tools


@pytest.mark.parametrize(
    ("method", "target", "body", "headers", "expected"),
    [
        ("GET", "/sse", b"", SSE_HEADERS, AUTHENTICATION_REQUIRED),
        ("HEAD", "/sse", b"", SSE_HEADERS, b""),
        ("POST", "/messages/?session_id=0", b"{}", {"Content-Type": "application/json"}, AUTHENTICATION_REQUIRED),
    ],
    ids=["GET-stream", "HEAD-stream", "POST-message"],
)
async def test_an_unauthenticated_request_on_the_sse_boot_is_refused_401(
    method: str, target: str, body: bytes, headers: dict[str, str], expected: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with served(monkeypatch, manifest("none"), transport="sse") as server:
        status, _headers, payload = await raw_request(server.origin, method, target, body=body, headers=headers)
    assert (status, payload) == (401, expected)


async def test_an_administrator_session_on_the_sse_boot_is_admitted(monkeypatch: pytest.MonkeyPatch) -> None:
    async with served(monkeypatch, manifest("none"), transport="sse") as server:
        tools = await sse_session_tools(f"{server.base_url}/sse", bearer(ADMIN_KEY), ResponseLog())
    assert TOOL_NAME in tools


@pytest.mark.parametrize(("method", "body"), [("GET", AUTHENTICATION_REQUIRED), ("HEAD", b"")], ids=["GET", "HEAD"])
async def test_an_unauthenticated_stream_under_the_sub_mcp_mount_is_refused_401(
    method: str, body: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with served(monkeypatch, manifest("none")) as server:
        await app.sub_app.mcp_sub_app_router.register_sub_mcp_app(SUB_MCP_SLUG, [TOOL_NAME], transport="sse")
        status, _headers, payload = await raw_request(
            server.origin, method, f"/app/{SUB_MCP_SLUG}/sse", headers=SSE_HEADERS
        )
    assert (status, payload) == (401, body)


async def test_an_unauthenticated_post_to_a_streamable_sub_mcp_app_is_refused_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with served(monkeypatch, manifest("none")) as server:
        await app.sub_app.mcp_sub_app_router.register_sub_mcp_app(SUB_MCP_SLUG, [TOOL_NAME], transport="http")
        status, _headers, payload = await raw_request(
            server.origin, "POST", f"/app/{SUB_MCP_SLUG}", body=INITIALIZE_BODY, headers=MCP_POST_HEADERS
        )
    assert (status, payload) == (401, AUTHENTICATION_REQUIRED)


async def test_an_administrator_session_on_a_streamable_sub_mcp_app_is_admitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with served(monkeypatch, manifest("none")) as server:
        await app.sub_app.mcp_sub_app_router.register_sub_mcp_app(SUB_MCP_SLUG, [TOOL_NAME], transport="http")
        tools = await streamable_session_tools(
            f"{server.base_url}/app/{SUB_MCP_SLUG}", bearer(ADMIN_KEY), ResponseLog()
        )
    assert tools == [TOOL_NAME]


async def test_an_unauthenticated_post_to_the_embedded_streamable_endpoint_is_refused_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with served(monkeypatch, manifest("none"), prefix="/host") as server:
        status, _headers, payload = await raw_request(
            server.origin, "POST", "/host/mcp", body=INITIALIZE_BODY, headers=MCP_POST_HEADERS
        )
    assert (status, payload) == (401, AUTHENTICATION_REQUIRED)


async def test_an_administrator_session_on_the_embedded_streamable_endpoint_is_admitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with served(monkeypatch, manifest("none"), prefix="/host") as server:
        tools = await streamable_session_tools(f"{server.base_url}/mcp", bearer(ADMIN_KEY), ResponseLog())
    assert TOOL_NAME in tools
