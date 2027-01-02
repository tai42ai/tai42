"""Each call of an open MCP session is judged on the sign-in details of the request that carries it.

The assembled app runs under uvicorn on a loopback port with the real access-control stack. One
person holds two tokens whose sign-in details differ, and her policy opens one operation on one of
them alone. A session opened with either token goes on with the other: the operation's tool answers
as its route does for the token of the call, on every transport and on the sub-MCP mounts.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import httpx
import pytest
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent
from tai42_contract.access_control.identity import AuthIdentity, IdentityProvider

from tai42_skeleton.app.instance import app

from .._identity_provider import keep_identity_provider_registered
from ._served_app import (
    IGNORE_UNCLOSED_SSE_READER,
    MCP_CALL_TIMEOUT_S,
    REQUEST_TIMEOUT_S,
    bearer,
    install_access_control,
    served,
)

pytestmark = IGNORE_UNCLOSED_SSE_READER

TOOL = "list_tools"
ROUTE = "/api/tools"
USER = "alice"
ADMITTED, REFUSED = "token-admitted", "token-refused"
SIGN_INS: Mapping[str, dict[str, Any]] = {
    ADMITTED: {"sub": USER, "email": "a@site.example"},
    REFUSED: {"sub": USER, "email": "b@site.example"},
}
MANIFEST = {"default_routers": "all", "api_tools": {"include": [TOOL]}}
DOORS = ["http-main", "http-stateless", "sse-main", "http-mount", "sse-mount"]


class _SignIns(IdentityProvider):
    """One person, whose sign-in details are those of the token she presents."""

    async def validate_token(self, token: str) -> AuthIdentity | None:
        claims = SIGN_INS.get(token)
        return None if claims is None else AuthIdentity(user_id=USER, claims=claims)


@pytest.fixture
def _signed_in(monkeypatch: pytest.MonkeyPatch, process_env_restored: None, route_registry_restored: None) -> None:
    access = install_access_control(monkeypatch)
    access.pg.add_policy(
        USER,
        scopes=["*"],
        condition={"content": f'.request.path != "{ROUTE}" or .identity.email == "a@site.example"'},
    )
    monkeypatch.setattr(app.config.config_manager, "read_env", dict)
    keep_identity_provider_registered(monkeypatch, "sign-ins", lambda _settings: _SignIns())


class _Token(httpx.Auth):
    """Signs each request with the token held as it is sent."""

    def __init__(self, token: str) -> None:
        self.token = token

    def auth_flow(self, request: httpx.Request):
        request.headers.update(bearer(self.token))
        yield request


@asynccontextmanager
async def _door(monkeypatch: pytest.MonkeyPatch, door: str) -> AsyncIterator[tuple[str, str]]:
    """Serve the app and yield its origin and the URL a session opens at on ``door``."""
    transport, _, where = door.partition("-")
    main = "sse" if door == "sse-main" else "http"
    async with served(monkeypatch, MANIFEST, transport=main, stateless_http=where == "stateless") as server:
        path = "/sse" if transport == "sse" else "/mcp"
        if where == "mount":
            await app.sub_app.mcp_sub_app_router.register_sub_mcp_app("svc", [TOOL], transport=transport)
            path = "/app/svc/sse" if transport == "sse" else "/app/svc"
        yield server.origin, f"{server.base_url}{path}"


@asynccontextmanager
async def _session(url: str, door: str, token: _Token) -> AsyncIterator[ClientSession]:
    timeout = timedelta(seconds=MCP_CALL_TIMEOUT_S)
    if door.startswith("sse"):
        async with (
            sse_client(url, auth=token, timeout=REQUEST_TIMEOUT_S) as (read, write),
            ClientSession(read, write, read_timeout_seconds=timeout) as session,
        ):
            await session.initialize()
            yield session
        return
    async with (
        httpx.AsyncClient(auth=token, timeout=MCP_CALL_TIMEOUT_S) as client,
        streamable_http_client(url, http_client=client) as (read, write, _session_id),
        ClientSession(read, write, read_timeout_seconds=timeout) as session,
    ):
        await session.initialize()
        yield session


@pytest.mark.usefixtures(_signed_in.__name__)
@pytest.mark.parametrize("opened_with", [ADMITTED, REFUSED])
@pytest.mark.parametrize("door", DOORS)
async def test_a_session_s_call_is_judged_as_the_route_judges_the_token_that_carries_it(
    monkeypatch: pytest.MonkeyPatch, door: str, opened_with: str
) -> None:
    async with _door(monkeypatch, door) as (origin, url), httpx.AsyncClient(base_url=origin) as routes:
        token = _Token(opened_with)
        async with _session(url, door, token) as session:
            for carried_by in (ADMITTED, REFUSED, ADMITTED):
                token.token = carried_by
                route = await routes.get(ROUTE, headers=bearer(carried_by))
                called = await session.call_tool(TOOL, {})
                assert (route.status_code == 200, not called.isError) == (carried_by == ADMITTED,) * 2, called
                if carried_by == REFUSED:
                    refusal = called.content[0]
                    assert isinstance(refusal, TextContent)
                    assert "policy condition rejected" in refusal.text
