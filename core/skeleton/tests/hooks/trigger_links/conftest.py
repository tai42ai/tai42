"""Trigger-link-local store fixtures: a redis-backed store over the shared fake, an
in-memory store, and a factory that installs an in-memory manager mid-test."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.hooks import trigger_link_backup, trigger_links
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.managers.redis_hooks_manager import RedisHooksManager
from tai42_skeleton.hooks.settings import HooksSettings


@pytest.fixture
def store(monkeypatch, fake_redis):
    """A redis-backed trigger-link store over the fake: ``get_hooks_manager`` returns
    a ``RedisHooksManager`` (never in-memory) and the trigger-link modules' and the manager's
    ``client_ctx`` yield the SAME fake, so verifier reads and store writes share it."""
    import tai42_skeleton.hooks.managers.redis_hooks_manager as rhm

    manager = RedisHooksManager(HooksSettings())
    for module in (trigger_links, trigger_link_backup):
        monkeypatch.setattr(module, "get_hooks_manager", lambda: manager)
        monkeypatch.setattr(module, "client_ctx", client_ctx_yielding(fake_redis))
    monkeypatch.setattr(rhm, "client_ctx", client_ctx_yielding(fake_redis))
    return SimpleNamespace(manager=manager, redis=fake_redis, settings=manager.settings)


@pytest.fixture
def in_memory_store(monkeypatch):
    manager = InMemoryHooksManager(HooksSettings())
    for module in (trigger_links, trigger_link_backup):
        monkeypatch.setattr(module, "get_hooks_manager", lambda: manager)
    return SimpleNamespace(manager=manager)


@pytest.fixture
def in_memory_store_factory(monkeypatch):
    def _install():
        manager = InMemoryHooksManager(HooksSettings())
        for module in (trigger_links, trigger_link_backup):
            monkeypatch.setattr(module, "get_hooks_manager", lambda: manager)
        return manager

    return _install
