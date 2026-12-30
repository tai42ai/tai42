"""Fixtures for the ElevenLabs tool and client tests.

The package is contract-facing and cannot import the skeleton app, so a capturing
``tai42_app`` records what the tool module registers when it is (re)imported. The
``stub_server`` and ``elevenlabs_env`` fixtures stand in for the ElevenLabs API and for
the tool's settings, so no test reaches a real ElevenLabs host.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.connectors import ConnectionCredential, ResolvedConnection, bound_call_connection
from tai42_kit.net.testing import RoutedReplyServer, StubReply, routed_reply_server
from tai42_kit.plugins.testing import RecordingTools, registrations_loader
from tai42_kit.settings import reset_all_settings


def elevenlabs_connection(*, api_key: str | None = "key_test") -> ResolvedConnection:
    """A served ElevenLabs connection; ``None`` leaves the key field out of it."""
    return ResolvedConnection(
        id="0b6f6d0e-2f6a-4f4c-9a3c-5d1e2f3a4b5c",
        connector_id="elevenlabs",
        connector_display_name="ElevenLabs",
        way="api_key",
        kind="form",
        owner="alice",
        shared=False,
        enabled_sub_services=[],
        single=True,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        credential_written_at=datetime(2026, 1, 1, tzinfo=UTC),
        credential=ConnectionCredential(fields={} if api_key is None else {"api_key": SecretStr(api_key)}),
    )


def transcript_reply(text: str) -> StubReply:
    """ElevenLabs' answer to a transcribed file: every field it always sends."""
    body = {"language_code": "eng", "language_probability": 0.98, "text": text, "words": []}
    return 200, {"Content-Type": "application/json"}, json.dumps(body)


def _recording_app() -> SimpleNamespace:
    return SimpleNamespace(tools=RecordingTools())


@pytest.fixture
def load_registrations() -> Iterator[Callable[[str], Any]]:
    """Return a loader that (re)imports a module under a capturing app and hands
    back the app so the test can read ``app.tools.registered``. The previously
    bound app is restored afterwards so other tests are unaffected."""
    with registrations_loader(_recording_app) as load:
        yield load


@pytest.fixture
def stub_server() -> Iterator[RoutedReplyServer]:
    """A real localhost server recording every request and answering via a settable
    responder, used as the ElevenLabs host."""
    with routed_reply_server(lambda _request: transcript_reply("hello")) as server:
        yield server


@pytest.fixture
def elevenlabs_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    """Bind the call's ElevenLabs connection and configure the settings through real env
    parsing. Any ``ELEVENLABS_*`` name is removed first so the ambient environment cannot
    leak in."""
    for key in list(os.environ):
        if key.startswith("ELEVENLABS_"):
            monkeypatch.delenv(key, raising=False)

    stack = ExitStack()

    def configure(
        *, api_key: str | None = "key_test", api_base_url: str | None = None, timeout: float | None = None
    ) -> None:
        if api_base_url is not None:
            monkeypatch.setenv("ELEVENLABS_API_BASE_URL", api_base_url)
        if timeout is not None:
            monkeypatch.setenv("ELEVENLABS_HTTP_TIMEOUT_SECONDS", str(timeout))
        stack.enter_context(bound_call_connection(elevenlabs_connection(api_key=api_key)))
        reset_all_settings()

    reset_all_settings()
    with stack:
        yield configure
    reset_all_settings()
