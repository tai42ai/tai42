"""A remote MCP tool bound on the app's server, with a client stand-in that records what is sent.

``remote_tool`` is a tool descriptor as a remote server advertises it, its output schema the
server's (none by default); ``served`` binds it on the app's server under an app context and
patches the adapter's client with the one given: a ``WireClient``, whose ``sent`` lists the arguments
of every remote call in order, or a pooled client.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any, ClassVar, cast
from unittest.mock import patch

import mcp.types
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_kit.clients.impl.mcp import FastMCPClient

from tai42_skeleton.app.instance import app
from tai42_skeleton.tools.naming import normalized_name

_CLIENT = "tai42_skeleton.tools.adapters.mcp_tool_to_func.FastMCPClient"

SERVER_TITLE = "srv"
TOOL_NAME = "probe"


class WireClient:
    """A ``FastMCPClient`` stand-in recording the arguments of every ``call_tool_mcp``."""

    def __init__(self, response: mcp.types.CallToolResult) -> None:
        self._response = response
        self.sent: list[dict[str, Any]] = []

    def current(self, *, config: TaiMCPConfig) -> Any:
        outer = self

        class _Session:
            async def __aenter__(self) -> _Session:
                return self

            @staticmethod
            async def __aexit__(*exc: object) -> bool:
                return False

            @staticmethod
            async def call_tool_mcp(name: str, arguments: dict[str, Any], meta: Any = None, timeout: Any = None) -> Any:
                outer.sent.append(arguments)
                return outer._response

        return _Session()


def tool_result(text: str = '{"done": true}', *, is_error: bool = False) -> mcp.types.CallToolResult:
    return mcp.types.CallToolResult(content=[mcp.types.TextContent(type="text", text=text)], isError=is_error)


def server_config() -> TaiMCPConfig:
    return TaiMCPConfig(title=SERVER_TITLE, config=MCPConfig(type="http", url="http://x/mcp"))


def remote_tool(input_schema: dict[str, Any], output_schema: dict[str, Any] | None = None) -> mcp.types.Tool:
    class _T:
        name = TOOL_NAME
        description = "probe"
        inputSchema: ClassVar[dict[str, Any]] = input_schema
        outputSchema: ClassVar[dict[str, Any]] = output_schema or {}
        title = None
        annotations = None
        icons = None

    return cast(mcp.types.Tool, _T())


@contextlib.contextmanager
def wire(client: WireClient | FastMCPClient):
    """Route every remote call of the adapter to ``client``."""
    with patch(_CLIENT, return_value=client):
        yield client


def bind_remote_tool(input_schema: dict[str, Any], output_schema: dict[str, Any] | None = None) -> str:
    """Bind the remote tool on the app's server (inside an app context); return its bound name."""
    manifest = app._tool_binding._require_manifest()
    manifest.include_title_mcp_tools_map[SERVER_TITLE] = frozenset()
    manifest.exclude_title_mcp_tools_map[SERVER_TITLE] = frozenset()
    app._tool_binding.mcp_tools(server_config(), [remote_tool(input_schema, output_schema)])
    return normalized_name(SERVER_TITLE, TOOL_NAME)


@contextlib.asynccontextmanager
async def served(
    input_schema: dict[str, Any],
    client: WireClient | FastMCPClient,
    manifest: Any = None,
    *,
    output_schema: dict[str, Any] | None = None,
) -> AsyncIterator[str]:
    """An app context with the remote tool bound and its calls routed to ``client``; yields its bound name."""
    from tai42_skeleton.manifest import Manifest

    async with app.app_context(manifest if manifest is not None else Manifest.model_validate({})):
        name = bind_remote_tool(input_schema, output_schema)
        with wire(client):
            yield name
