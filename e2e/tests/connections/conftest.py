"""Fixtures the connection suites share: fresh MCP servers per test, and the discovered-servers profile's root key."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.managed_mcp import ManagedHttpMcpServer
from tai42_e2e.stack import TaiStack
from tai42_e2e.started_servers import started
from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer

from ._custom_support import HeaderMcpServer


@pytest.fixture
def server() -> Iterator[OAuthMcpServer]:
    yield from started(OAuthMcpServer())


@pytest.fixture
def second_server() -> Iterator[OAuthMcpServer]:
    yield from started(OAuthMcpServer())


@pytest.fixture
def key_server() -> Iterator[HeaderMcpServer]:
    yield from started(HeaderMcpServer())


@pytest.fixture
def served(tmp_path: Path) -> Iterator[ManagedHttpMcpServer]:
    """An MCP server by its URL, which asks for no credential."""
    yield from started(ManagedHttpMcpServer(tmp_path))


@pytest.fixture
def root(discovered_connectors_stack: TaiStack) -> ApiClient:
    """The discovered-servers profile's root key, on its first replica."""
    return discovered_connectors_stack.api(port=discovered_connectors_stack.port_a)
