"""Tests for the refcounted per-``session_key`` guard in the ``request`` tool.

The guard serializes concurrent same-key requests (so a pooled session's shared curl options are
never clobbered, and one call's cookies never reach a call that asked for none) while evicting
each key's entry once no holder or waiter references it.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_kit.net import url_guard
from tai42_kit.net.url_guard import UrlGuardSettings

from tai42_toolbox._internal.tools import http_client
from tai42_toolbox.tools.request import request


def test_distinct_key_sequential_guards_leave_map_empty() -> None:
    # Each distinct key gets its own entry while held and is evicted on release, so after N
    # sequential guards the loop's inner map is empty — no per-key growth.
    async def scenario() -> None:
        for key in ("a", "b", "c", "d", "e"):
            async with http_client._session_guard(key):
                pass
        loop = asyncio.get_running_loop()
        assert http_client._session_locks.get(loop) == {}

    asyncio.run(scenario())


def test_concurrent_same_key_guards_serialize_and_evict() -> None:
    # Two concurrent same-key guards run strictly one-at-a-time (never
    # interleaved), and once both complete the shared entry is gone.
    async def scenario() -> None:
        order: list[str] = []
        first_in = asyncio.Event()
        release_first = asyncio.Event()

        async def first() -> None:
            async with http_client._session_guard("k"):
                order.append("enter-1")
                first_in.set()
                await release_first.wait()
                order.append("exit-1")

        async def second() -> None:
            await first_in.wait()
            async with http_client._session_guard("k"):
                order.append("enter-2")
                order.append("exit-2")

        t1 = asyncio.ensure_future(first())
        t2 = asyncio.ensure_future(second())
        await first_in.wait()
        # Let the second worker reach the guard and block on the shared lock
        # before the first releases it.
        await asyncio.sleep(0)
        release_first.set()
        await asyncio.gather(t1, t2)

        assert order == ["enter-1", "exit-1", "enter-2", "exit-2"]
        loop = asyncio.get_running_loop()
        assert http_client._session_locks.get(loop) == {}

    asyncio.run(scenario())


def test_waiter_reuses_the_same_lock_object() -> None:
    # A waiter arriving while a holder is inside references the SAME entry (refcount 2) and the SAME lock.
    async def scenario() -> None:
        holder_in = asyncio.Event()
        release = asyncio.Event()
        captured: dict[str, object] = {}

        async def holder() -> None:
            async with http_client._session_guard("k"):
                loop = asyncio.get_running_loop()
                captured["holder_lock"] = http_client._session_locks[loop]["k"][0]
                holder_in.set()
                await release.wait()

        async def waiter() -> None:
            async with http_client._session_guard("k"):
                loop = asyncio.get_running_loop()
                captured["waiter_lock"] = http_client._session_locks[loop]["k"][0]

        t_holder = asyncio.ensure_future(holder())
        await holder_in.wait()
        t_waiter = asyncio.ensure_future(waiter())
        # One scheduling turn lets the waiter enter the guard, increment the
        # refcount, and block on the still-held lock.
        await asyncio.sleep(0)
        loop = asyncio.get_running_loop()
        assert http_client._session_locks[loop]["k"][1] == 2
        release.set()
        await asyncio.gather(t_holder, t_waiter)

        assert captured["holder_lock"] is captured["waiter_lock"]
        assert http_client._session_locks.get(loop) == {}

    asyncio.run(scenario())


@pytest.mark.usefixtures("curl_app")
@pytest.mark.parametrize("guarded", [True, False])
def test_overlapping_calls_on_one_key_start_without_each_others_cookies(
    monkeypatch: pytest.MonkeyPatch, local_server: Any, guarded: bool
) -> None:
    # Every answer sets a cookie, so a jar cleared before the wait for the lock would hold the first call's.
    settings = UrlGuardSettings(enabled=guarded, allow_cidrs=["127.0.0.0/8"])
    monkeypatch.setattr(url_guard, "url_guard_settings", lambda: settings)

    async def overlap() -> None:
        await asyncio.gather(
            request(f"{local_server.base_url}/", session_key="k"),
            request(f"{local_server.base_url}/", session_key="k"),
        )

    asyncio.run(overlap())
    assert local_server.received_cookies == [None, None]
