"""A coroutine method made to take a moment, so a test can act while a call of it is under way."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from .replaced_method import replace_method

# How long each call of a slowed method waits before it runs.
_SLOWED_CALL_SECONDS = 0.05


def slowed_call(patch: pytest.MonkeyPatch, owner: object, name: str) -> asyncio.Event:
    """Make ``owner``'s coroutine method ``name`` wait a moment before each call; the event is set as one starts."""
    started = asyncio.Event()

    def _slowed(original: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def _call(*args: object, **kwargs: object) -> object:
            started.set()
            await asyncio.sleep(_SLOWED_CALL_SECONDS)
            return await original(*args, **kwargs)

        return _call

    replace_method(patch, owner, name, _slowed)
    return started
