"""The Redis checkpoint store under test on a live Redis: threads written through its saver, their keys read and aged
beside it. And thread names a search index would split, fold, trim or read as a query, each with its neighbours."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from langgraph.checkpoint.base import empty_checkpoint

from tai42_kit.llm.checkpoint import SharedValue, keep_checkpoint_thread
from tai42_kit.llm.checkpoint.checkpoint_registry import checkpoint_registry

from ._real_redis import real_redis_url

AGED_SECONDS = 50
#: The first part of every kind of key a thread holds.
KEY_KINDS = {"checkpoint", "checkpoint_latest", "checkpoint_write", "write_keys_zset", "tai42"}

#: A name and its neighbours, the names an index could take for it; ``%`` stands for the test's own token.
NAMED_BESIDE = [
    pytest.param("model-call:p:%a|b", [], id="or"),
    pytest.param("a%|b%", ["a%", "b%"], id="or-of-two-threads"),
    pytest.param("|%", [], id="or-first"),
    pytest.param("bridge:r:p/Doe%, Jane", ["bridge:r:p/Doe%", "Jane%"], id="comma"),
    pytest.param("日本%,語", [], id="comma-beyond-ascii"),
    pytest.param("case%", ["Case%"], id="lowercase"),
    pytest.param("Case%", ["case%"], id="capital"),
    pytest.param("é%", ["É%"], id="lowercase-beyond-ascii"),
    pytest.param(" lead%", ["lead%"], id="blank-first"),
    pytest.param("%trail ", ["%trail"], id="blank-last"),
    pytest.param("a`%b", [], id="backquote"),
    pytest.param("a\x01%b", ["a%b"], id="control-character"),
    pytest.param("a%:b", ["a%"], id="colon"),
    pytest.param("a%@2cb", ["a%,b"], id="another-names-encoding"),
]


def named(template: str, token: str) -> str:
    """``template`` carrying ``token``, its ``@`` a percent sign."""
    return template.replace("%", token).replace("@", "%")


class LiveRedisStore:
    """The store, its saver and its client."""

    def __init__(self, url: str, resource: Any, saver: Any) -> None:
        self.url, self.resource, self.saver = url, resource, saver
        self.client = resource.handle.client

    async def write(self, thread_id: str, namespace: str = "", writes: int = 1, value: Any = None) -> dict[str, Any]:
        """Put one checkpoint holding a shared ``value``, and its pending writes; returns its config."""
        checkpoint = empty_checkpoint()
        version = self.saver.get_next_version(None, None)
        checkpoint["channel_values"] = {"v": SharedValue({"held": value})}
        checkpoint["channel_versions"] = {"v": version}
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": namespace}}
        saved = await self.saver.aput(config, checkpoint, {"source": "input", "step": 0, "parents": {}}, {"v": version})
        await self.saver.aput_writes(saved, [(f"c{index}", index) for index in range(writes)], task_id="task-1")
        return saved

    async def listed(self, thread_id: str) -> list[tuple[str, str]]:
        """The name and checkpoint id of each checkpoint the listing of ``thread_id`` gives."""
        tuples = self.saver.alist({"configurable": {"thread_id": thread_id}})
        return [
            (t.config["configurable"]["thread_id"], t.config["configurable"]["checkpoint_id"]) async for t in tuples
        ]

    async def ttls(self, token: str) -> dict[str, int]:
        """Each key whose name holds ``token``, with its life in seconds."""
        keys = [key async for key in self.client.scan_iter(match=f"*{token}*", count=5000)]
        pipeline = self.client.pipeline(transaction=False)
        for key in keys:
            pipeline.ttl(key)
        return dict(zip((key.decode() for key in keys), await pipeline.execute(), strict=True))

    async def age(self, token: str, seconds: int = AGED_SECONDS) -> dict[str, int]:
        """Cut the life of each key whose name holds ``token`` to ``seconds``."""
        pipeline = self.client.pipeline(transaction=False)
        for key in await self.ttls(token):
            pipeline.expire(key, seconds)
        await pipeline.execute()
        return await self.ttls(token)

    async def keep(self, thread_id: str, life: timedelta) -> datetime:
        """Keep ``thread_id`` for ``life`` from now; returns until when."""
        until = datetime.now(UTC) + life
        await keep_checkpoint_thread(thread_id, until=until, provider="redis", conn_string=self.url)
        return until


@asynccontextmanager
async def live_redis_store() -> AsyncIterator[LiveRedisStore]:
    """The deployment's store on the live Redis, through the registry."""
    url = real_redis_url()
    registry = checkpoint_registry()
    resource = await registry.resource("redis", url)
    try:
        yield LiveRedisStore(url, resource, await registry.get_checkpointer("redis", url))
    finally:
        await registry.close_all()


def key_kinds(keys: dict[str, int]) -> set[str]:
    """The kinds of ``keys``."""
    return {key.split(":", 1)[0] for key in keys}
