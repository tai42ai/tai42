"""Shared fixtures for the interactions router tests."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from tai42_contract.app import tai42_app

from tai42_skeleton.app import instance
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.interactions import InteractionStore
from tai42_skeleton.interactions import helper as helper_module
from tai42_skeleton.interactions import served_media as served_media_module
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.operations import interactions as ops

from ..._deployment_settings import set_public_base_url
from ..._fakes.caller_identity import deployment_caller
from ..._fakes.settling_channel import record_settles
from ..._interactions_store import configure_interactions_store

# The router registers its routes on the bound handle at import, so it is imported under the process app.
with tai42_app.bound(instance.build_app()):
    from tai42_skeleton.routers import interactions as router


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    # the interactions surface is OFF with no Redis. These tests exercise the ON
    # feature, so configure its store — the fake connection still stands in; only the
    # presence gate reads this env var.
    configure_interactions_store(monkeypatch)


@pytest.fixture(autouse=True)
def _deployment_caller() -> Iterator[None]:
    # A door always runs with its caller bound; with access control off that is the deployment.
    with deployment_caller():
        yield


@pytest.fixture
def wired(monkeypatch, fake_redis, fake_client_ctx):
    set_public_base_url(monkeypatch, "https://cb.example")
    settings = InteractionsSettings()
    monkeypatch.setattr(router, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(router, "interactions_settings", lambda: settings)
    # The answer door is an operation in ``operations.interactions``; it reads
    # ``client_ctx``/``interactions_settings`` from that module, so the same seams
    # are wired there too (the router patches still cover the callback/stream
    # handlers that stay in the router).
    monkeypatch.setattr(ops, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(ops, "interactions_settings", lambda: settings)
    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(helper_module, "interactions_settings", lambda: settings)
    # The media door reads both stores through the shared stored-media reader.
    monkeypatch.setattr(served_media_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(served_media_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(helper_module.secrets, "token_urlsafe", lambda n: "TKT")
    store = InteractionStore(settings.key_prefix)
    # A delivered question's end settles its channel; every channel name resolves to a neutral settling one.
    settles = record_settles(monkeypatch)
    return SimpleNamespace(settings=settings, store=store, fake=fake_redis, monkeypatch=monkeypatch, settles=settles)


@pytest.fixture
def verifier_registry(process_app_bound: TaiMCP):
    """The process app's verifier registry with ``tai42_app`` bound to it; the
    callback route resolves verifiers from here. Cleared after the test."""
    reg = process_app_bound._webhook_verifier_registry
    try:
        yield reg
    finally:
        reg.reset()
