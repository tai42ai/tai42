"""The pre-flight connection a Postgres client opens before its pool, faked."""

from __future__ import annotations

from typing import Self


class FakeProbe:
    """A pre-flight connection that accepts the ``async with`` and records its close."""

    def __init__(self) -> None:
        self.closed = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        self.closed = True
        return False
