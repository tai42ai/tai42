"""Bind a null app to the ``tai42_app`` handle before any package import, and provide fixtures
shared across the tool and helper suites.

The Stripe tools register through ``tai42_app`` at import time, so a no-op app must be bound before
importing a module; individual tests rebind to a capturing or behavior-providing fake.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.clients.testing import PooledClients
from tai42_kit.net.testing import ConfiguredReplyServer, configured_reply_server, url_guard_disabled
from tai42_kit.plugins.testing import RecordingTools


class _FakeInteractions:
    """Serves the platform's callback prefix; ``None`` stands for a deployment with no public base."""

    def __init__(self) -> None:
        self.prefix: str | None = None

    def callback_url_prefix(self) -> str | None:
        return self.prefix


#: The one interactions facet every fake app here exposes; ``stripe_env(public_base=...)`` sets it.
fake_interactions = _FakeInteractions()


@pytest.fixture
def interactions_facet() -> _FakeInteractions:
    return fake_interactions


class _NullApp:
    tools = RecordingTools()
    interactions = fake_interactions


_null_app = _NullApp()
tai42_app.bind(_null_app)


@pytest.fixture
def null_app() -> _NullApp:
    return _null_app


class _ClientsApp:
    clients = PooledClients()
    interactions = fake_interactions


@pytest.fixture
def curl_app() -> Iterator[None]:
    """Bind an app whose ``clients.client_ctx`` is tai42-kit's real pool, so the Stripe tools run
    against a live curl session. Restores the prior app."""
    with tai42_app.bound(_ClientsApp()):
        yield


@pytest.fixture
def local_server() -> Iterator[ConfiguredReplyServer]:
    """A real localhost HTTP server on an ephemeral port for the redirect-target tests (the curl
    client cannot be intercepted by an httpx-level mock)."""
    with configured_reply_server() as server:
        yield server


@pytest.fixture(autouse=True)
def _guard_disabled_by_default() -> Iterator[None]:
    """Isolate the SSRF guard for the tool tests: clear any ambient ``TAI_URL_GUARD_*`` env and
    disable the guard by default (the Stripe calls hit a loopback stub it would block)."""
    with url_guard_disabled():
        yield
