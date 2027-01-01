"""The unit of a states facet stand-in that keeps the write sets it has written."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import override

from tai42_contract.states import ApplyResult, StateBatchWrite, UnitCommitResult

from tai42_skeleton.states.service.unit import _StateUnit


class FakeSetUnit(_StateUnit):
    """Stages a write set and commits it through ``write``; a set whose key is in ``recorded`` is not written."""

    def __init__(
        self, recorded: set[str], write: Callable[[list[StateBatchWrite]], Awaitable[UnitCommitResult]]
    ) -> None:
        self._recorded = recorded
        self._write = write
        self._writes: list[StateBatchWrite] = []

    @override
    async def stage(
        self, writes: list[StateBatchWrite], *, on_outcome: Sequence[StateBatchWrite] = ()
    ) -> list[ApplyResult]:
        if on_outcome:
            raise NotImplementedError("this facet holds nothing for a reply")
        self._writes.extend(writes)
        return [ApplyResult(applied=True) for _ in writes]

    @override
    async def commit(self, *, set_key: str | None = None) -> UnitCommitResult:
        if set_key in self._recorded:
            return UnitCommitResult()
        result = await self._write(self._writes)
        if set_key is not None:
            self._recorded.add(set_key)
        return result

    @classmethod
    @asynccontextmanager
    async def opened(
        cls, recorded: set[str], write: Callable[[list[StateBatchWrite]], Awaitable[UnitCommitResult]]
    ) -> AsyncIterator[FakeSetUnit]:
        yield cls(recorded, write)
