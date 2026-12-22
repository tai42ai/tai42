"""A coroutine function standing in for an async callable whose answer the test fixes."""

from __future__ import annotations

from collections.abc import Callable
from types import CoroutineType
from typing import Any


def async_returning[T](value: T) -> Callable[..., CoroutineType[Any, Any, T]]:
    """A coroutine function that takes any arguments and returns ``value``."""

    async def returning(*_args: Any, **_kwargs: Any) -> T:
        return value

    return returning
