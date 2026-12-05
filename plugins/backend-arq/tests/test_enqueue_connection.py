"""The arq enqueue connection rides the kit's pooled Redis client across requests and reloads.

An enqueue a request makes opens its connection in the kit's pool, which outlives the
request; the pooled connection keeps no context of that request. A reload that re-imports
the plugin leases the same pooled client again instead of opening a second pool. The Redis
server is an in-process fake served over TCP, so connections open real transports. The
context case runs on asyncio and, where it exists, uvloop.
"""

from __future__ import annotations

import asyncio
import contextvars
import gc
import importlib
import sys
import weakref
from collections.abc import Callable

import pytest
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import cache_registry

import tai42_backend_arq
from tai42_backend_arq import pool
from tai42_backend_arq import settings as settings_module

_request: contextvars.ContextVar[object] = contextvars.ContextVar("request")

_LOOP_FACTORIES: list[tuple[str, Callable[[], asyncio.AbstractEventLoop]]] = [("asyncio", asyncio.new_event_loop)]
if sys.platform != "win32":
    import uvloop

    _LOOP_FACTORIES.append(("uvloop", uvloop.new_event_loop))


class _Marker:
    """An object only the enqueuing request's context holds."""


async def _marker_alive_after_an_enqueue() -> bool:
    async def request() -> weakref.ref[_Marker]:
        marker = _Marker()
        _request.set(marker)
        async with pool.arq_connection() as arq_redis:
            assert await arq_redis.enqueue_job("tool_execution") is not None
        return weakref.ref(marker)

    try:
        marker = await asyncio.create_task(request())
        await asyncio.sleep(0.1)
        gc.collect()
        await asyncio.sleep(0)
        gc.collect()
        return marker() is not None
    finally:
        await release_loop_bound_resources()


@pytest.mark.usefixtures("redis_url")
@pytest.mark.parametrize(
    "loop_factory",
    [
        # A signal handler never ends a test blocked in uvloop (the loop hands the handler's exception to its
        # exception handler), so a test on uvloop takes the thread method.
        pytest.param(factory, id=name, marks=pytest.mark.timeout(method="thread") if name == "uvloop" else ())
        for name, factory in _LOOP_FACTORIES
    ],
)
def test_an_enqueue_connection_keeps_no_context_of_the_request_that_opened_it(
    loop_factory: Callable[[], asyncio.AbstractEventLoop],
) -> None:
    assert asyncio.run(_marker_alive_after_an_enqueue(), loop_factory=loop_factory) is False


@pytest.mark.usefixtures("redis_url")
async def test_a_reload_re_import_leases_the_same_pooled_client(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        async with pool.arq_connection() as boot:
            boot_pool = boot.connection_pool
        # The re-import replaces the modules in ``sys.modules`` and on the package; both are
        # restored after the test, so the rest of the suite keeps the modules it imported.
        for name in ("pool", "settings"):
            monkeypatch.delitem(sys.modules, f"tai42_backend_arq.{name}")
            monkeypatch.setattr(tai42_backend_arq, name, getattr(tai42_backend_arq, name))
        reloaded = importlib.import_module("tai42_backend_arq.pool")
        async with reloaded.arq_connection() as after_reload:
            assert after_reload.connection_pool is boot_pool
    finally:
        # The re-import re-bound the one settings accessor to the re-imported module's class;
        # bind it back to the module the rest of the suite holds.
        cache_registry._CACHE_CLEARS[f"{settings_module.__name__}.arq_settings"].rebind(settings_module.ArqSettings)
        await release_loop_bound_resources()
