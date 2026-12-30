"""Fixtures for the Stripe tool tests.

The package is contract-facing and cannot import the skeleton app, so a capturing ``tai42_app``
records what each module registers when it is (re)imported, letting a test assert the tool name.
The ``stub_server`` and ``stripe_env`` fixtures stand in for the Stripe API and the interaction
callback door and for the tools' settings, so no test reaches a real Stripe host.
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
    """Return a loader that (re)imports a module under a capturing app and hands
    back the app so the test can read ``app.tools.registered``.

    The previously bound app is restored afterwards so other tests are
    unaffected.
    """
    with registrations_loader(_recording_app) as load:
        yield load


def _default_responder(_request: dict[str, Any]) -> StubReply:
    return 200, {"Content-Type": "application/json"}, '{"data": {"status": "answered"}}'


@pytest.fixture
def stub_server() -> Iterator[RoutedReplyServer]:
    """A real localhost server recording every request and answering via a settable responder,
    used as the Stripe API and/or the interaction callback door (routed by path)."""
    with routed_reply_server(_default_responder) as server:
        yield server


@pytest.fixture
def stripe_env(monkeypatch: pytest.MonkeyPatch, interactions_facet: Any) -> Iterator[Callable[..., None]]:
    """Bind the call's Stripe connection and configure the Stripe settings through real env parsing.

    ``secret_key`` is the connection's key field (``None``: no key field at all). Any ``STRIPE_*`` and
    the two unprefixed names are removed first so the ambient environment cannot leak in.

    ``public_base`` is the platform's public base: the fake interactions facet serves the callback
    prefix the platform would mint under it (``""`` leaves the platform with no public base).
    """
    import os

    for key in list(os.environ):
        if key.startswith("STRIPE_") or key in ("TAI_BRIDGE_CALLBACK_SECRET", "TAI_PUBLIC_BASE_URL"):
            monkeypatch.delenv(key, raising=False)
    stack = ExitStack()

    def configure(
        *,
        secret_key: str | None = "sk_test_123",
        api_base: str | None = None,
        bridge_secret: str | None = "bridge-secret",
        public_base: str | None = None,
        interval: float | None = None,
    ) -> None:
        fields = {} if secret_key is None else {"secret_key": SecretStr(secret_key)}
        stack.enter_context(
            bound_call_connection(
                ResolvedConnection(
                    id="0b6f6d0e-2f6a-4f4c-9a3c-5d1e2f3a4b5c",
                    connector_id="stripe",
                    connector_display_name="Stripe",
                    way="secret_key",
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
        if api_base is not None:
            monkeypatch.setenv("STRIPE_API_BASE", api_base)
        if bridge_secret is not None:
            monkeypatch.setenv("TAI_BRIDGE_CALLBACK_SECRET", bridge_secret)
        if public_base is not None:
            interactions_facet.prefix = f"{public_base.rstrip('/')}/api/interactions/callback/" if public_base else None
        if interval is not None:
            monkeypatch.setenv("STRIPE_RECONCILE_ANSWER_INTERVAL_SECONDS", str(interval))
        reset_all_settings()

    interactions_facet.prefix = None
    reset_all_settings()
    with stack:
        yield configure
    interactions_facet.prefix = None
    reset_all_settings()
