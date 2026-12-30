"""What the custom connectors' sets share: the MCP servers they are made over, the people using them, and their acts."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastmcp import FastMCP
from starlette.responses import RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from tai42_e2e._threaded import ThreadedServer
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_key_for, signed_in_member
from tai42_e2e.ports import allocate_port
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import answer_of, call_as, refusal_text
from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer

#: What ``ping`` answers on every server here.
PONG = {"ok": "pong"}

#: A credential of one field, sent as the header ``X-Api-Key`` after a prefix, and the way it is connected under.
KEY_CREDENTIAL = {
    "kind": "form",
    "fields": [{"name": "X-Api-Key", "label": "API key", "secret": True, "required": True, "prefix": "Key "}],
}
KEY_WAY = "credentials"
KEY_FIELD = "x_api_key"


class HeaderMcpServer:
    """An MCP server that asks for no sign-in and keeps the headers of every request it met."""

    def __init__(self) -> None:
        self.host = "127.0.0.1"
        self.port = allocate_port()
        #: Where every request is redirected to instead of being served; ``None`` serves them.
        self.redirect_to: str | None = None
        self.requests: list[dict[str, str]] = []
        self._server = ThreadedServer(self._build_app(), self.host, self.port, lifespan="on", start_deadline=15.0)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/mcp"

    def start(self) -> None:
        self._server.start()

    def stop(self) -> None:
        self._server.stop()

    def _build_app(self) -> ASGIApp:
        mcp = FastMCP("e2e-header-mcp")

        @mcp.tool
        def ping() -> dict:
            """Return ``{"ok": "pong"}``."""
            return PONG

        @mcp.tool
        def echo(payload: str) -> dict:
            """Return ``{"echoed": payload}``."""
            return {"echoed": payload}

        served = mcp.http_app(path="/mcp", stateless_http=True, json_response=True)

        async def recorded(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] == "http" and scope["path"] == "/mcp":
                self.requests.append({k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]})
                if self.redirect_to is not None:
                    await RedirectResponse(self.redirect_to, status_code=307)(scope, receive, send)
                    return
            await served(scope, receive, send)

        return recorded


def _segment(value: dict[str, str]) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()


class IdentityOAuthMcpServer(OAuthMcpServer):
    """The OAuth MCP fixture whose token answers carry an id token of :attr:`claims`."""

    def __init__(self) -> None:
        super().__init__()
        self.claims: dict[str, str] = {}

    def _issue(self, client_id: str, requested: list[str], resource: str | None) -> dict[str, Any]:
        id_token = f"{_segment({'alg': 'none'})}.{_segment(self.claims)}.signature"
        return {**super()._issue(client_id, requested, resource), "id_token": id_token}


class PostOnlyOAuthMcpServer(OAuthMcpServer):
    """The OAuth MCP fixture whose sign-in service does not list ``client_secret_basic``."""

    def _metadata_document(self) -> dict[str, Any]:
        methods = ["client_secret_post", "none"]
        return {**super()._metadata_document(), "token_endpoint_auth_methods_supported": methods}


@dataclass(frozen=True)
class Person:
    """A principal, the client they act through, and a key of theirs for the tool calls."""

    principal: str
    api: ApiClient
    token: str


async def administrator(stack: TaiStack, uniq: Callable[[str], str]) -> Person:
    """An administrator signed in, with a key of their own."""
    root = stack.api(port=stack.port_a)
    principal, api = await signed_in_member(stack, root, uniq, role="admin")
    _key_id, token = await mint_key_for(root, uniq, principal, scopes=["*"])
    return Person(principal, api, token)


async def resolved(stack: TaiStack, token: str | None, connector_id: str) -> str:
    """The id of the connection of ``connector_id`` the holder of ``token`` is served."""
    return answer_of(await call_as(stack, token, "e2e_resolve_connection", {"connector_id": connector_id}))["resolved"]


async def resolver_refusal(stack: TaiStack, token: str | None, connector_id: str) -> str:
    """The text the holder of ``token`` is refused a connection of ``connector_id`` with."""
    return refusal_text(await call_as(stack, token, "e2e_resolve_connection", {"connector_id": connector_id}))


__all__ = [
    "KEY_CREDENTIAL",
    "KEY_FIELD",
    "KEY_WAY",
    "PONG",
    "HeaderMcpServer",
    "IdentityOAuthMcpServer",
    "Person",
    "PostOnlyOAuthMcpServer",
    "administrator",
    "resolved",
    "resolver_refusal",
]
