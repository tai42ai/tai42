"""Lifecycle handler registration/running and the tool-reloader dispatch."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tai42_skeleton.app.lifecycle import handlers as handlers_module
from tai42_skeleton.app.lifecycle.errors import UnknownToolKindError

from ._doubles import _Mixin


def test_handlers_register_and_run_sync_and_async():
    m = _Mixin()
    order: list[str] = []

    @m._on_startup
    def s1():
        order.append("s1")

    @m._on_shutdown
    def d1():
        order.append("d1")

    @m._on_reload
    def r1():
        order.append("r1")

    assert s1 in m._startup_handlers.values()
    assert d1 in m._shutdown_handlers.values()
    assert r1 in m._reload_handlers.values()

    async def a():
        order.append("async")

    asyncio.run(m._run_handlers([s1, a]))
    assert order == ["s1", "async"]


def test_run_handlers_swallows_for_shutdown_but_raises_when_asked(caplog):
    m = _Mixin()

    async def boom():
        raise RuntimeError("handler boom")

    # Default (the shutdown path): recover, but log loudly — never a
    # truly-silent drop.
    with caplog.at_level(logging.ERROR):
        asyncio.run(m._run_handlers([boom]))
    assert "handler boom" in caplog.text
    # Startup/reload paths: surface loudly.
    with pytest.raises(RuntimeError, match=r"lifecycle handlers failed.*boom"):
        asyncio.run(m._run_handlers([boom], raise_on_error=True))


def test_tool_reloader_sync_and_default_result():
    m = _Mixin()

    @m._tool_reloader("plugin_consumer")
    def _reload(action, name):
        return None  # falsy -> default result dict synthesized

    out = asyncio.run(m._run_tool_reload("plugin_consumer", "reload", "f1"))
    assert out == {"kind": "plugin_consumer", "action": "reload", "name": "f1", "status": "ok"}


def test_tool_reloader_async_passthrough_result():
    m = _Mixin()

    @m._tool_reloader("plugin_consumer")
    async def _reload(action, name):
        return {"custom": True}

    assert asyncio.run(m._run_tool_reload("plugin_consumer", "remove", "f1")) == {"custom": True}


def test_run_tool_reload_unknown_kind_and_bad_action_raise():
    m = _Mixin()
    with pytest.raises(ValueError, match="delete"):
        asyncio.run(m._run_tool_reload("plugin_consumer", "delete", "x"))
    m._tool_reloader("plugin_consumer")(lambda action, name: None)
    with pytest.raises(UnknownToolKindError, match=r"'no_such_kind'; the kinds are: plugin_consumer$"):
        asyncio.run(m._run_tool_reload("no_such_kind", "reload", "x"))


async def test_a_periodic_loop_is_the_serving_generations_and_ends_with_it(monkeypatch):
    m = _Mixin()
    epoch = SimpleNamespace(register_periodic_loop=MagicMock())
    monkeypatch.setattr(handlers_module, "current_epoch", lambda: epoch)

    async def cancel() -> None: ...

    m._register_periodic_loop(cancel)
    epoch.register_periodic_loop.assert_called_once_with(cancel)
