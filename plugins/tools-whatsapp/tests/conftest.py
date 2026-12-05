"""Bind a null app to the ``tai42_app`` handle before any package import, and provide the
curl-backed app and SSRF-guard fixtures shared across the tool suites.

The WhatsApp tools register through ``tai42_app`` at import time, so a no-op app must be bound
before importing a module; individual tests rebind to a capturing or curl-backed fake. The null app
records each tool's declared tags so the native-tags test can read them back.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.clients.testing import PooledClients
from tai42_kit.net.testing import ConfiguredReplyServer, configured_reply_server, url_guard_disabled
from tai42_kit.plugins.testing import RecordingTools


class _NullApp:
    tools = RecordingTools()


_null_app = _NullApp()
tai42_app.bind(_null_app)


@pytest.fixture
def null_app() -> _NullApp:
    return _null_app


class _ClientsApp:
    clients = PooledClients()


@pytest.fixture
def curl_app() -> Iterator[None]:
    """Bind an app whose ``clients.client_ctx`` is tai42-kit's real pool, so the tools run against a
    live curl session (a loopback stub). Restores the prior app."""
    with tai42_app.bound(_ClientsApp()):
        yield


@pytest.fixture
def local_server() -> Iterator[ConfiguredReplyServer]:
    """A real localhost HTTP server on an ephemeral port for the redirect-target test (the curl
    client cannot be intercepted by a transport-level mock): a redirect target that records every
    request it receives, so a test can prove it was never contacted."""
    with configured_reply_server() as server:
        yield server


@pytest.fixture(autouse=True)
def _guard_disabled_by_default() -> Iterator[None]:
    """Isolate the SSRF guard for the tool tests: clear any ambient ``TAI_URL_GUARD_*`` env and
    disable the guard by default (the Graph calls hit a loopback stub it would block)."""
    with url_guard_disabled():
        yield
