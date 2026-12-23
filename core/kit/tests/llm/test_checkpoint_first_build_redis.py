"""Two processes setting up one empty Redis checkpoint store at once: each comes back with a store set up whole. On a
live Redis, whose own refusal of an index that is there already decides it (see ``_real_redis``)."""

from __future__ import annotations

import uuid
from collections import Counter
from typing import Any

import pytest
from redisvl.index import AsyncSearchIndex

from tai42_kit.llm.checkpoint import delete_checkpoint_thread
from tai42_kit.llm.checkpoint.checkpoint import create_checkpoint_resource, get_saver_from_resource

from ._live_redis_store import live_redis_store

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("noop_monitoring")]


@pytest.mark.parametrize("raced", [{"checkpoint"}, {"checkpoint_write"}, {"checkpoint", "checkpoint_write"}])
async def test_what_the_later_of_two_builders_writes_is_read_by_the_earlier(
    monkeypatch: pytest.MonkeyPatch, raced: set[str]
) -> None:
    looked: Counter[str] = Counter()
    exists = AsyncSearchIndex.exists

    async def seen_missing_at_first(index: Any) -> bool:
        looked[index.name] += 1
        return await exists(index) and not (index.name in raced and looked[index.name] == 1)

    async with live_redis_store() as earlier:
        monkeypatch.setattr(AsyncSearchIndex, "exists", seen_missing_at_first)
        resource, close = await create_checkpoint_resource("redis", earlier.url)
        try:
            later = get_saver_from_resource("redis", resource)
            thread = uuid.uuid4().hex
            saved: Any = await earlier.write(thread, writes=0)
            await later.aput_writes(saved, [("asked", "how many?")], task_id="task-1")
            read = await earlier.saver.aget_tuple(saved)
            assert read is not None
            assert read.pending_writes == [("task-1", "asked", "how many?")]
            assert raced <= looked.keys()
            await delete_checkpoint_thread(earlier.saver, thread, provider="redis")
        finally:
            await close()
