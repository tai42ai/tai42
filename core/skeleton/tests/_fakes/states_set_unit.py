"""The unit of a states facet stand-in that keeps the write sets it has written."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager

from tai42_contract.states import StateBatchWrite, UnitCommitResult


class FakeSetUnit:
    """Stages a write set and commits it through ``write``; a set whose key is in ``recorded`` is not written."""

    def __init__(
        self, recorded: set[str], write: Callable[[list[StateBatchWrite]], Awaitable[UnitCommitResult]]
    ) -> None:
        self._recorded = recorded
        self._write = write
        self._staged: list[StateBatchWrite] = []

    async def stage(self, writes: list[StateBatchWrite], *, on_outcome: Sequence[StateBatchWrite] = ()) -> None:
        if on_outcome:
            raise NotImplementedError("this facet holds nothing for a reply")
        self._staged.extend(writes)

    async def commit(self, *, set_key: str) -> UnitCommitResult:
        if set_key in self._recorded:
            return UnitCommitResult()
        result = await self._write(self._staged)
        self._recorded.add(set_key)
        return result

    @classmethod
    @asynccontextmanager
    async def opened(
        cls, recorded: set[str], write: Callable[[list[StateBatchWrite]], Awaitable[UnitCommitResult]]
    ) -> AsyncIterator[FakeSetUnit]:
        yield cls(recorded, write)
