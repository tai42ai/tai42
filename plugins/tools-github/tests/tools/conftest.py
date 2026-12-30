"""Fixtures for the GitHub tool tests.

The package is contract-facing and cannot import the skeleton app, so a capturing ``tai42_app``
records what each module registers when it is (re)imported, letting a test assert the tool name.
The ``stub_server`` and ``github_env`` fixtures stand in for the GitHub API and for the tools'
settings, so no test reaches a real GitHub host.
"""

from __future__ import annotations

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


def _recording_app() -> SimpleNamespace:
    return SimpleNamespace(tools=RecordingTools())


@pytest.fixture
def load_registrations() -> Iterator[Callable[[str], Any]]:
    """Return a loader that (re)imports a module under a capturing app and hands back the app so the
    test can read ``app.tools.registered``. The previously bound app is restored afterwards."""
    with registrations_loader(_recording_app) as load:
        yield load


def _default_responder(_request: dict[str, Any]) -> StubReply:
    return 200, {"Content-Type": "application/json"}, "[]"


@pytest.fixture
def stub_server() -> Iterator[RoutedReplyServer]:
    """A real localhost server recording every request and answering via a settable responder, used
    as the GitHub API (routed by path/query/count)."""
    with routed_reply_server(_default_responder) as server:
        yield server


@pytest.fixture
def github_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    """Bind the call's GitHub connection and configure the GitHub settings through real env parsing.

    ``token`` is the connection's token field (``None``: no token field at all); any
    ``TOOLS_GITHUB_*`` name is removed first so the ambient environment cannot leak in.
    """
    import os

    for key in list(os.environ):
        if key.startswith("TOOLS_GITHUB_"):
            monkeypatch.delenv(key, raising=False)
    stack = ExitStack()

    def configure(*, token: str | None = "gh-token", api_base: str | None = None) -> None:
        if api_base is not None:
            monkeypatch.setenv("TOOLS_GITHUB_API_BASE", api_base)
        fields = {} if token is None else {"token": SecretStr(token)}
        stack.enter_context(
            bound_call_connection(
                ResolvedConnection(
                    id="0b6f6d0e-2f6a-4f4c-9a3c-5d1e2f3a4b5c",
                    connector_id="github_tools",
                    connector_display_name="GitHub",
                    way="token",
                    kind="form",
                    owner="alice",
                    shared=False,
                    enabled_sub_services=[],
                    single=True,
                    created_at=datetime(2026, 1, 1, tzinfo=UTC),
                    credential_written_at=datetime(2026, 1, 1, tzinfo=UTC),
                    credential=ConnectionCredential(fields=fields),
                )
            )
        )
        reset_all_settings()

    reset_all_settings()
    with stack:
        yield configure
    reset_all_settings()
