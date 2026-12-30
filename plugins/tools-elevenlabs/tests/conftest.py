"""Bind a null app to the ``tai42_app`` handle before any package import, and
provide fixtures shared across the tool and client suites.

The ElevenLabs tool registers through ``tai42_app`` at import time, so a no-op app
must be bound before importing the tool module; individual tests rebind to a
capturing or behavior-providing fake.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.clients.testing import PooledClients
from tai42_kit.net.testing import ConfiguredReplyServer, configured_reply_server
from tai42_kit.plugins.testing import RecordingTools


class _NullApp:
    tools = RecordingTools()


tai42_app.bind(_NullApp())


class FakeResourceManager:
    """The platform's source loader: ``files`` by address; any other address is not found."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    async def load(self, source: str, *, with_mime: bool = True) -> tuple[bytes, str | None]:
        if source not in self.files:
            raise FileNotFoundError(source)
        return self.files[source], "application/octet-stream" if with_mime else None


@pytest.fixture
def resource_manager() -> Iterator[FakeResourceManager]:
    """Bind an app whose ``clients.client_ctx`` is tai42-kit's real pool, so the tool runs
    against a live curl session, and whose storage reads from the returned loader. Restores
    the prior app."""
    manager = FakeResourceManager()
    app = SimpleNamespace(clients=PooledClients(), storage=SimpleNamespace(resource_manager=manager))
    with tai42_app.bound(app):
        yield manager


@pytest.fixture
def local_server() -> Iterator[ConfiguredReplyServer]:
    """A real localhost HTTP server on an ephemeral port for the redirect-target
    test (the curl client cannot be intercepted by a transport-level mock)."""
    with configured_reply_server() as server:
        yield server
