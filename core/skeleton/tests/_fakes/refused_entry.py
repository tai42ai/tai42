"""A context manager whose entry fails."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any, NoReturn, override


class RefusedEntry(AbstractAsyncContextManager[Any]):
    """Raises a new ``refusal()`` on entry; the body never runs."""

    def __init__(self, refusal: Callable[[], BaseException]) -> None:
        self._refusal = refusal

    @override
    async def __aenter__(self) -> NoReturn:
        raise self._refusal()

    @override
    async def __aexit__(self, *_raised: object) -> None:
        """Nothing was entered."""
