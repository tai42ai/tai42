"""Fixtures for the Twilio tool and client tests.

The package is contract-facing and cannot import the skeleton app, so a capturing
``tai42_app`` records what each module registers when it is (re)imported, letting a
test assert the tool name. The ``stub_server`` and ``twilio_env`` fixtures stand in
for the Twilio REST API and for the tools' settings, so no test reaches a real
Twilio host.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_kit.net.testing import RoutedReplyServer, StubReply, routed_reply_server
from tai42_kit.plugins.testing import RecordingTools, registrations_loader
from tai42_kit.settings import reset_all_settings


def _recording_app() -> SimpleNamespace:
    return SimpleNamespace(tools=RecordingTools())


@pytest.fixture
def load_registrations() -> Iterator[Callable[[str], Any]]:
    """Return a loader that (re)imports a module under a capturing app and hands
    back the app so the test can read ``app.tools.registered``. The previously
    bound app is restored afterwards so other tests are unaffected."""
    with registrations_loader(_recording_app) as load:
        yield load


def _default_responder(_request: dict[str, Any]) -> StubReply:
    return 200, {"Content-Type": "application/json"}, '{"incoming_phone_numbers": [], "next_page_uri": null}'


@pytest.fixture
def stub_server() -> Iterator[RoutedReplyServer]:
    """A real localhost server recording every request and answering via a settable
    responder, used as the Twilio REST host."""
    with routed_reply_server(_default_responder) as server:
        yield server


@pytest.fixture
def twilio_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    """Configure the Twilio settings through real env parsing (so empty-string
    cases exercise the same path production does) and clear the settings cache.
    Any ``CHANNEL_TWILIO_*`` name is removed first so the ambient environment
    cannot leak in."""
    import os

    for key in list(os.environ):
        if key.startswith("CHANNEL_TWILIO_"):
            monkeypatch.delenv(key, raising=False)

    def configure(
        *,
        account_sid: str | None = "AC_test",
        auth_token: str | None = "token_test",
        api_base_url: str | None = None,
        timeout: float | None = None,
    ) -> None:
        if account_sid is not None:
            monkeypatch.setenv("CHANNEL_TWILIO_ACCOUNT_SID", account_sid)
        if auth_token is not None:
            monkeypatch.setenv("CHANNEL_TWILIO_AUTH_TOKEN", auth_token)
        if api_base_url is not None:
            monkeypatch.setenv("CHANNEL_TWILIO_API_BASE_URL", api_base_url)
        if timeout is not None:
            monkeypatch.setenv("CHANNEL_TWILIO_HTTP_TIMEOUT_SECONDS", str(timeout))
        reset_all_settings()

    reset_all_settings()
    yield configure
    reset_all_settings()
