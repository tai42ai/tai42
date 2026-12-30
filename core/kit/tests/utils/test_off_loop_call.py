"""A function of either kind is called from async code, a plain one off the event loop."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from collections.abc import Awaitable

from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tai42_kit.utils.off_loop_call import call_off_loop


async def test_the_loop_goes_on_while_a_plain_function_blocks() -> None:
    served = threading.Event()

    def blocks() -> bool:
        return served.wait(WAIT_TIMEOUT_S)

    asyncio.get_running_loop().call_soon(served.set)
    assert await call_off_loop(blocks) is True


async def test_a_plain_function_reads_the_context_of_its_caller() -> None:
    caller = contextvars.ContextVar("caller", default="nobody")
    caller.set("alice")
    assert await call_off_loop(caller.get) == "alice"


async def test_a_coroutine_function_and_an_awaitable_a_plain_one_returns_run_on_the_callers_loop() -> None:
    async def running_loop() -> asyncio.AbstractEventLoop:
        return asyncio.get_running_loop()

    def plain() -> Awaitable[asyncio.AbstractEventLoop]:
        return running_loop()

    assert await call_off_loop(running_loop) is asyncio.get_running_loop()
    assert await call_off_loop(plain) is asyncio.get_running_loop()


async def test_the_function_takes_an_argument_of_any_name() -> None:
    def joined(first: str, *, func: str) -> str:
        return first + func

    assert await call_off_loop(joined, "a", func="b") == "ab"
