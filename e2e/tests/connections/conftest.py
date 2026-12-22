"""Fixtures the connection suites share: a fresh OAuth-protected MCP server per test."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tai42_e2e.started_servers import started
from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer


@pytest.fixture
def server() -> Iterator[OAuthMcpServer]:
    yield from started(OAuthMcpServer())
