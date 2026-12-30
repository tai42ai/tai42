"""Fixtures for the WhatsApp tool tests.

The package is contract-facing and cannot import the skeleton app, so a capturing ``tai42_app``
records what each module registers when it is (re)imported, letting a test assert the tool name.
The ``stub_server`` fixture stands in for the Meta Graph API and ``whatsapp_env`` binds the call's
connection and configures the tools' settings, so no test reaches a real Graph host.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.connectors import ConnectionCredential, ResolvedConnection, bound_call_connection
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
    """Bind the call's WhatsApp connection and configure the WhatsApp settings through real env parsing.

    ``access_token`` and ``waba_id`` are the connection's. Every ``CHANNEL_WHATSAPP_*`` name is removed
    first so the ambient environment cannot leak in."""
    for key in list(os.environ):
        if key.startswith("CHANNEL_WHATSAPP_"):
            monkeypatch.delenv(key, raising=False)
    stack = ExitStack()

    def configure(
        *,
        access_token: str = "tok-123",
        waba_id: str = "WABA_1",
        api_base_url: str | None = None,
        timeout: float | None = None,
    ) -> None:
        stack.enter_context(
            bound_call_connection(
                ResolvedConnection(
                    id="0b6f6d0e-2f6a-4f4c-9a3c-5d1e2f3a4b5c",
                    connector_id="whatsapp",
                    connector_display_name="WhatsApp",
                    way="paste",
                    kind="form",
                    owner="alice",
                    shared=False,
                    account_identity="1000001",
                    details={"waba_id": waba_id, "display_phone_number": "+1 555 0100"},
                    enabled_sub_services=[],
                    single=False,
                    created_at=datetime(2026, 1, 1, tzinfo=UTC),
                    credential_written_at=datetime(2026, 1, 1, tzinfo=UTC),
                    credential=ConnectionCredential(fields={"access_token": SecretStr(access_token)}),
                )
            )
        )
        if api_base_url is not None:
            monkeypatch.setenv("CHANNEL_WHATSAPP_API_BASE_URL", api_base_url)
        if timeout is not None:
            monkeypatch.setenv("CHANNEL_WHATSAPP_HTTP_TIMEOUT_SECONDS", str(timeout))
        reset_all_settings()

    reset_all_settings()
    with stack:
        yield configure
    reset_all_settings()
