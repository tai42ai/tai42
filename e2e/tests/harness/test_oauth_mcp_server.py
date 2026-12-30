"""The OAuth MCP fixture's resource document lists its own sign-in service, or the ones a control names."""

from __future__ import annotations

import httpx
import pytest

from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer

pytestmark = pytest.mark.needs("no-stack")

_RESOURCE_DOCUMENT = "/.well-known/oauth-protected-resource/mcp"


def test_the_resource_document_lists_the_services_the_control_names() -> None:
    server = OAuthMcpServer()

    def listed() -> list[str]:
        return httpx.get(f"{server.base_url}{_RESOURCE_DOCUMENT}").json()["authorization_servers"]

    server.start()
    try:
        assert listed() == [server.base_url]
        for services in ([], [server.base_url, "http://127.0.0.1:9/other"]):
            server.set(authorization_servers=services)
            assert listed() == services
        server.set(authorization_servers=None)
        assert listed() == [server.base_url]
    finally:
        server.stop()
