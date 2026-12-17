"""The one delete of a checkpoint thread: repeated until the saver lists none of the thread, bounded, loud."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, cast

import pytest
from langgraph.checkpoint.base import BaseCheckpointSaver, empty_checkpoint
from langgraph.checkpoint.memory import InMemorySaver

from tai42_kit.llm.checkpoint import (
    CheckpointDeleteNotSupportedError,
    CheckpointThreadNotClearedError,
    delete_checkpoint_thread,
)


class _RefillingSaver:
    """A saver whose thread survives each delete round until ``rounds_to_clear`` rounds ran."""

    def __init__(self, rounds_to_clear: int) -> None:
        self.rounds_to_clear = rounds_to_clear
        self.deletes: list[str] = []
        self.listed: list[tuple[str, int | None]] = []
        self.listings_closed = 0

    async def adelete_thread(self, thread_id: str) -> None:
        self.deletes.append(thread_id)

    async def alist(self, config: Any, *, limit: int | None = None) -> AsyncIterator[Any]:
        thread_id = config["configurable"]["thread_id"]
        self.listed.append((thread_id, limit))
        try:
            if len(self.deletes) < self.rounds_to_clear:
                yield object()
                yield object()
        finally:
            self.listings_closed += 1


def _saver(fake: object) -> BaseCheckpointSaver:
    return cast("BaseCheckpointSaver", fake)


async def test_a_thread_listed_empty_after_one_round_is_deleted_once() -> None:
    saver = _RefillingSaver(rounds_to_clear=1)

    await delete_checkpoint_thread(_saver(saver), "t1", provider="memory")

    assert saver.deletes == ["t1"]
    assert saver.listed == [("t1", 1)]
    assert saver.listings_closed == 1


async def test_a_thread_that_survives_a_round_is_deleted_again() -> None:
    saver = _RefillingSaver(rounds_to_clear=3)

    await delete_checkpoint_thread(_saver(saver), "t1", provider="memory")

    assert saver.deletes == ["t1", "t1", "t1"]
    assert saver.listings_closed == 3


async def test_a_thread_that_survives_every_round_raises_after_100() -> None:
    saver = _RefillingSaver(rounds_to_clear=10_000)

    with pytest.raises(CheckpointThreadNotClearedError) as raised:
        await delete_checkpoint_thread(_saver(saver), "stuck", provider="memory")

    assert str(raised.value) == "thread stuck still holds checkpoints after 100 delete rounds"
    assert len(saver.deletes) == 100
    assert saver.listings_closed == 100


class _BaseDeleteSaver(BaseCheckpointSaver):
    """A saver that keeps the base's ``adelete_thread``."""


async def test_a_saver_without_its_own_delete_raises_the_kit_error() -> None:
    with pytest.raises(CheckpointDeleteNotSupportedError) as raised:
        await delete_checkpoint_thread(_BaseDeleteSaver(), "t1", provider="custom")

    assert str(raised.value) == (
        "checkpoint provider 'custom' exposes no adelete_thread, so a conversation thread's memory "
        "cannot be forgotten on it"
    )
    assert isinstance(raised.value.__cause__, NotImplementedError)


async def test_a_failing_delete_propagates_unchanged() -> None:
    class _Failing(_RefillingSaver):
        async def adelete_thread(self, thread_id: str) -> None:
            raise ConnectionError("the store is unreachable")

    with pytest.raises(ConnectionError, match=r"^the store is unreachable$"):
        await delete_checkpoint_thread(_saver(_Failing(rounds_to_clear=1)), "t1", provider="memory")


async def test_a_failing_listing_propagates_unchanged() -> None:
    class _FailingList(_RefillingSaver):
        async def alist(self, config: Any, *, limit: int | None = None) -> AsyncIterator[Any]:
            raise ConnectionError("the listing failed")
            yield

    saver = _FailingList(rounds_to_clear=1)
    with pytest.raises(ConnectionError, match=r"^the listing failed$"):
        await delete_checkpoint_thread(_saver(saver), "t1", provider="memory")
    assert saver.deletes == ["t1"]


async def test_the_in_memory_saver_loses_the_thread_and_keeps_the_others() -> None:
    saver = InMemorySaver()
    for thread_id in ("gone", "kept"):
        await saver.aput(
            {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
            empty_checkpoint(),
            {"source": "input", "step": 0, "parents": {}},
            {},
        )

    await delete_checkpoint_thread(saver, "gone", provider="memory")

    assert [tup async for tup in saver.alist({"configurable": {"thread_id": "gone"}})] == []
    assert len([tup async for tup in saver.alist({"configurable": {"thread_id": "kept"}})]) == 1
