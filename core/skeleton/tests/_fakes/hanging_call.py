"""A stand-in for any awaited call that signals it was entered and then never returns."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, NoReturn


def hang_signalling(entered: asyncio.Event) -> Callable[..., Awaitable[NoReturn]]:
    """A stand-in for any awaited call: it sets ``entered`` and then never returns."""

    async def _hang(*args: Any, **kwargs: Any) -> NoReturn:
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable: the stand-in call never returns")

    return _hang
