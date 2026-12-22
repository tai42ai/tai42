"""The test-only tools whose return can be read only once, and ``kept_object``, which returns the object named."""

from __future__ import annotations

import functools
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

from tai42_contract.app import tai42_app
from tests.tools._handed_returns import CALLER, OBJECTS


@tai42_app.tools.tool
def yielding():
    """Yield three numbers."""
    yield from range(3)


@tai42_app.tools.tool
async def yielding_async():
    """Yield three numbers from a coroutine."""
    for number in range(3):
        yield number


@tai42_app.tools.tool
def mapping():
    """Return a map over three numbers."""
    return map(int, "012")


@tai42_app.tools.tool
async def mapping_async():
    """Return a map over three numbers from a coroutine."""
    return map(int, "012")


def _unawaited(func: Callable[..., Any]) -> Callable[..., Any]:
    """The plain function that returns what ``func`` returns, a coroutine left for its caller to await."""

    @functools.wraps(func)
    def call(*args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    return call


@tai42_app.tools.tool
@_unawaited
async def coroutine_of_a_list():
    """Return a coroutine of three numbers."""
    return [0, 1, 2]


@tai42_app.tools.tool
@_unawaited
async def coroutine_of_a_map() -> Iterator[int]:
    """Return a coroutine of a map over three numbers."""
    return map(int, "012")


@tai42_app.tools.tool
def async_generator() -> AsyncIterator[int]:
    """Return an async generator of three numbers."""

    async def numbers() -> AsyncIterator[int]:
        for number in range(3):
            yield number

    return numbers()


@tai42_app.tools.tool
def failing_partway():
    """Yield once, then fail."""
    yield 0
    raise ValueError("upstream broke")


@tai42_app.tools.tool
def yielding_its_caller():
    """Yield what ``CALLER`` holds while the body runs."""
    yield CALLER.get()


@tai42_app.tools.tool
def kept_object(name: str) -> Any:
    """Return the object ``name`` itself."""
    return OBJECTS[name]


@tai42_app.tools.tool
async def kept_object_async(name: str) -> Any:
    """Return the object ``name`` itself from a coroutine."""
    return OBJECTS[name]
