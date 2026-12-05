"""Shared fixtures and helpers for the ``webhooks`` backup-section tests: the
redis-backed and in-memory hooks stores, the execution-gate toggles, and the
trigger-link record builder.
"""

from __future__ import annotations

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz import execution as execution_module
from tai42_skeleton.hooks import trigger_link_backup, trigger_links
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.managers.redis_hooks_manager import RedisHooksManager
from tai42_skeleton.hooks.settings import HooksSettings

from .._fakes.ownership_check import set_ownership_gate
from .._fakes.template_renderer import FakeTemplateRenderer
from ..access_control.conftest import FakeAccessControlPg, install_access_control_stores
from ..access_control.conftest import FakeRedis as FakeAccessControlRedis
from ..hooks.conftest import FakeRedis


@pytest.fixture(autouse=True)
def _every_test_with_execution_gate_off(execution_gate_off: None) -> None:
    """Access control OFF, so the import's token-free-evaluable assertion short-circuits
    and these oracles stay on the section's own envelope. ``policy_store`` turns it on."""


@pytest.fixture
def store(monkeypatch):
    """A redis-backed hooks + trigger store shared by the section and the trigger
    module, over one fake redis."""
    import tai42_skeleton.hooks.cache as cache
    import tai42_skeleton.hooks.managers.redis_hooks_manager as rhm

    fake = FakeRedis()
    manager = RedisHooksManager(HooksSettings())
    ctx = client_ctx_yielding(fake)
    for module in (trigger_links, trigger_link_backup):
        monkeypatch.setattr(module, "get_hooks_manager", lambda: manager)
        monkeypatch.setattr(module, "client_ctx", ctx)
    monkeypatch.setattr(cache, "get_hooks_manager", lambda: manager)
    monkeypatch.setattr(rhm, "client_ctx", ctx)
    return type("Store", (), {"manager": manager, "redis": fake, "settings": manager.settings})()


@pytest.fixture
def in_memory_store(monkeypatch):
    import tai42_skeleton.hooks.cache as cache

    manager = InMemoryHooksManager(HooksSettings())
    for module in (trigger_links, trigger_link_backup):
        monkeypatch.setattr(module, "get_hooks_manager", lambda: manager)
    monkeypatch.setattr(cache, "get_hooks_manager", lambda: manager)
    return type("Store", (), {"manager": manager})()


@pytest.fixture
def policy_store(monkeypatch):
    """The execution gate ON over a fake policy store and condition renderer.

    Exposes ``add_policy``, ``rendered`` and ``executed``. Every runs_as key a record
    names must be seeded — an unseeded key is refused by the gate's existence half."""
    from types import SimpleNamespace

    pg = FakeAccessControlPg()
    renderer = FakeTemplateRenderer()
    install_access_control_stores(monkeypatch, pg, FakeAccessControlRedis())
    # One settings object for the whole test, as the cached accessor answers in production,
    # so a batch reaches one policy enforcer (memoized on the settings object).
    settings = AccessControlSettings(enable=True)
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: settings)
    set_ownership_gate(monkeypatch, enable=True)
    with tai42_app.bound(SimpleNamespace(storage=SimpleNamespace(resource_manager=renderer))):
        yield SimpleNamespace(add_policy=pg.add_policy, rendered=renderer.rendered, executed=pg.executed)


def _wipe(store) -> None:
    store.redis._strings.clear()
    store.redis._hashes.clear()


def _link_record(name: str, runs_as: str | None, topic: str = "t") -> dict:
    return {
        "name": name,
        "topic": topic,
        "runs_as": runs_as,
        "runs_as_fingerprint": None if runs_as is None else "fp",
        "require_api_key": False,
        "tool_kwargs": None,
        "owner": "deployment",
        "visibility": "private",
        "shared_with": None,
        "enabled": True,
        "created_at": "2026-07-21T00:00:00+00:00",
        "expires_at": None,
    }
