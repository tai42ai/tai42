"""A roll hold whose entry fails as a store refusing the session would."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


@asynccontextmanager
async def refused_roll_hold() -> AsyncIterator[None]:
    """Raise ``ConnectionError`` on entry; the body never runs."""
    raise ConnectionError("the store refused the session")
    yield
