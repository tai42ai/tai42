"""Fixtures for the WhatsApp tool tests.

The package is contract-facing and cannot import the skeleton app, so a capturing ``tai42_app``
records what each module registers when it is (re)imported, letting a test assert the tool name.
The ``stub_server`` fixture stands in for the Meta Graph API and ``whatsapp_env`` configures the
tools' settings through real env parsing, so no test reaches a real Graph host.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_kit.net.testing import RoutedReplyServer, StubReply, StubResponder, routed_reply_server
from tai42_kit.plugins.testing import RecordingTools, registrations_loader
from tai42_kit.settings import reset_all_settings


def _recording_app() -> SimpleNamespace:
    return SimpleNamespace(tools=RecordingTools())


@pytest.fixture
def load_registrations() -> Iterator[Callable[[str], Any]]:
    """Return a loader that (re)imports a module under a capturing app and hands back the app so the
    test can read ``app.tools.registered``. The previously bound app is restored afterwards."""
    with registrations_loader(_recording_app) as load:
        yield load


def json_responder(body: str, *, code: int = 200) -> StubResponder:
    """A responder answering every request with ``code`` and the JSON text ``body``."""

    def responder(_request: dict[str, Any]) -> StubReply:
        return code, {"Content-Type": "application/json"}, body

    return responder


def _default_responder(_request: dict[str, Any]) -> StubReply:
    return 200, {"Content-Type": "application/json"}, "{}"


@pytest.fixture
def stub_server() -> Iterator[RoutedReplyServer]:
    """A real localhost server recording every request and answering via a settable responder, used
    as the Meta Graph API."""
    with routed_reply_server(_default_responder) as server:
        yield server


@pytest.fixture
def whatsapp_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    """Configure the WhatsApp settings through real env parsing (so empty-string cases exercise the
    production path) and clear the settings cache. Every ``CHANNEL_WHATSAPP_*`` name is removed
    first so the ambient environment cannot leak in."""
    for key in list(os.environ):
        if key.startswith("CHANNEL_WHATSAPP_"):
            monkeypatch.delenv(key, raising=False)

    def configure(
        *,
        access_token: str | None = "tok-123",
        waba_id: str | None = "WABA_1",
        api_base_url: str | None = None,
        timeout: float | None = None,
    ) -> None:
        if access_token is not None:
            monkeypatch.setenv("CHANNEL_WHATSAPP_ACCESS_TOKEN", access_token)
        if waba_id is not None:
            monkeypatch.setenv("CHANNEL_WHATSAPP_WABA_ID", waba_id)
        if api_base_url is not None:
            monkeypatch.setenv("CHANNEL_WHATSAPP_API_BASE_URL", api_base_url)
        if timeout is not None:
            monkeypatch.setenv("CHANNEL_WHATSAPP_HTTP_TIMEOUT_SECONDS", str(timeout))
        reset_all_settings()

    reset_all_settings()
    yield configure
    reset_all_settings()
