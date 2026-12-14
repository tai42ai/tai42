"""Tests written as coroutines, on a loop whose time a test moves on."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from functools import wraps
from typing import Any


class _MovedLoop(asyncio.SelectorEventLoop):
    """A loop whose clock runs ahead of the host's by the seconds a test let pass."""

    passed_seconds = 0.0

    def time(self) -> float:
        return super().time() + self.passed_seconds


def let_pass(seconds: float) -> None:
    """Move the loop's clock on at once: every timer due within ``seconds`` is due now."""
    loop = asyncio.get_running_loop()
    assert isinstance(loop, _MovedLoop)
    loop.passed_seconds += seconds


def asynchronous[**P](test: Callable[P, Coroutine[Any, Any, None]]) -> Callable[P, None]:
    """Run ``test`` on an event loop of its own."""

    @wraps(test)
    def run(*args: P.args, **kwargs: P.kwargs) -> None:
        asyncio.run(test(*args, **kwargs), loop_factory=_MovedLoop)

    return run
