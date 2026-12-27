"""The Redis checkpoint saver the kit builds: LangGraph's, its threads stored under names its search index holds.

Its public methods take and return the caller's thread name; everything below them, the library's own methods
among it, is given the stored form (:mod:`tai42_kit.llm.checkpoint.redis_thread_name`).
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from contextlib import aclosing
from typing import TYPE_CHECKING, Any, Final, cast

from langgraph.checkpoint.redis.aio import AsyncRedisSaver
from langgraph.checkpoint.redis.base import CHECKPOINT_PREFIX, CHECKPOINT_WRITE_PREFIX
from langgraph.checkpoint.redis.key_registry import CheckpointKeyRegistry
from langgraph.checkpoint.redis.util import to_storage_safe_id
from redis.exceptions import WatchError
from redisvl.query import CountQuery, FilterQuery
from redisvl.query.filter import Tag

from tai42_kit.llm.checkpoint.checkpoint import CheckpointDeleteError
from tai42_kit.llm.checkpoint.redis_search import WholeAnswerIndex
from tai42_kit.llm.checkpoint.redis_thread_name import (
    decode_thread_name,
    encode_thread_name,
    encode_thread_name_for_write,
)

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import ChannelVersions, Checkpoint, CheckpointMetadata, CheckpointTuple
    from redis.asyncio import Redis as AsyncRedis
    from redis.asyncio.client import Pipeline

    from tai42_kit.llm.checkpoint.stores.redis import RedisCheckpointValueStore

# Documents per search of a thread's keys.
_THREAD_PAGE: Final = 1000

# Keys per command of a thread's delete.
_KEY_BATCH: Final = 500

_DELETE_ROUNDS: Final = 100

_DOCUMENT_KEYS: Final = (f"{CHECKPOINT_PREFIX}:", f"{CHECKPOINT_WRITE_PREFIX}:")


def _with_thread(config: RunnableConfig, thread_id: Any) -> RunnableConfig:
    """``config`` naming ``thread_id`` as its thread."""
    return {**config, "configurable": {**config["configurable"], "thread_id": thread_id}}  # pyright: ignore[reportTypedDictNotRequiredAccess]


def _thread(config: RunnableConfig) -> Any:
    return config["configurable"]["thread_id"]  # pyright: ignore[reportTypedDictNotRequiredAccess]


def _tuple_with_thread(found: CheckpointTuple, thread_id: Any) -> CheckpointTuple:
    """``found`` naming ``thread_id`` as its thread, in its config and its parent's."""
    parent = found.parent_config
    return found._replace(
        config=_with_thread(found.config, thread_id),
        parent_config=None if parent is None else _with_thread(parent, thread_id),
    )


class GuardedAsyncRedisSaver(AsyncRedisSaver):
    """The Redis checkpoint saver the kit builds.

    Checkpoint metadata is stored exactly as the library stores it: the saver reads metadata back with
    a plain JSON parse and no reviver, so no codec envelope may reach it. A stored value the
    serializer's reviver cannot decode is recorded for the read in progress (the library returns such
    a value raw on its checkpoint-document path), and the kit's saver raises it once the read ends.
    A thread is written only under a name the index can find again; a longer one raises
    :class:`~tai42_kit.llm.checkpoint.redis_thread_name.CheckpointThreadNameError`. Deleting a thread
    removes every document it holds. A search the server does not answer in full raises
    :class:`~tai42_kit.llm.checkpoint.redis_search.CheckpointSearchIncompleteError`.
    """

    def __init__(self, *, redis_client: AsyncRedis, search_client: AsyncRedis, **options: Any) -> None:
        """A saver over ``redis_client`` that searches through ``search_client``, a RESP3 client; it owns neither."""
        self._search_client = search_client
        super().__init__(redis_client=redis_client, **options)

    def create_indexes(self) -> None:
        """Build the checkpoint and the pending-write index without connecting to Redis."""
        clients = {"redis_client": self._redis, "search_client": self._search_client}
        self.checkpoints_index = WholeAnswerIndex.from_dict(self.checkpoints_schema, **clients)
        self.checkpoint_writes_index = WholeAnswerIndex.from_dict(self.writes_schema, **clients)

    # -- writes --------------------------------------------------------------- #
    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
        stream_mode: str = "values",
    ) -> RunnableConfig:
        """Store a checkpoint of the thread ``config`` names."""
        thread_id = _thread(config)
        stored = _with_thread(config, encode_thread_name_for_write(thread_id))
        saved = await super().aput(stored, checkpoint, metadata, new_versions, stream_mode)
        return _with_thread(saved, thread_id)

    async def aput_writes(
        self, config: RunnableConfig, writes: Sequence[tuple[str, Any]], task_id: str, task_path: str = ""
    ) -> None:
        """Store pending writes of the checkpoint ``config`` names."""
        stored = _with_thread(config, encode_thread_name_for_write(_thread(config)))
        await super().aput_writes(stored, writes, task_id, task_path)

    # -- reads ---------------------------------------------------------------- #
    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        """The checkpoint ``config`` names, its thread's newest where it names none."""
        thread_id = _thread(config)
        found = await super().aget_tuple(_with_thread(config, encode_thread_name(thread_id)))
        return None if found is None else _tuple_with_thread(found, thread_id)

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,  # noqa: A002 -- the library's parameter name
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        """The checkpoints of the thread ``config`` or ``filter`` names, of every thread where neither does."""
        if config:
            config = _with_thread(config, encode_thread_name(_thread(config)))
        if filter and "thread_id" in filter:
            filter = {**filter, "thread_id": encode_thread_name(filter["thread_id"])}  # noqa: A001
        listed = cast(
            "AsyncGenerator[CheckpointTuple]", super().alist(config, filter=filter, before=before, limit=limit)
        )
        async with aclosing(listed) as tuples:
            async for found in tuples:
                yield _tuple_with_thread(found, decode_thread_name(_thread(found.config)))

    def checkpoint_key(self, thread_id: str, checkpoint_ns: str, checkpoint_id: str) -> str:
        """The key of one checkpoint's document."""
        return self._make_redis_checkpoint_key_cached(encode_thread_name(thread_id), checkpoint_ns, checkpoint_id)

    async def thread_key_pages(self, thread_id: str) -> AsyncIterator[list[str]]:
        """Every key the saver holds for ``thread_id``, in pages: documents, latest pointers and write registries.

        A page is read at its offset, so a document of an earlier page that leaves the store or is written
        again during the read hides one of a later page. Keep a page's keys before reading the next, so that
        none leaves; a thread written to during the read may have keys no page names.
        """
        stored = encode_thread_name(thread_id)
        async for page in self._document_pages(self.checkpoints_index, stored):
            namespaces = {document["checkpoint_ns"] for document in page}
            pointers = [self._make_redis_checkpoint_latest_key(stored, namespace) for namespace in namespaces]
            yield [document["id"] for document in page] + pointers
        async for page in self._document_pages(self.checkpoint_writes_index, stored):
            written = {(document["checkpoint_ns"], document["checkpoint_id"]) for document in page}
            registries = [CheckpointKeyRegistry.make_write_keys_zset_key(stored, *at) for at in written]
            yield [document["id"] for document in page] + registries

    # -- deletes -------------------------------------------------------------- #
    async def adelete_thread(self, thread_id: str) -> None:
        """Delete every checkpoint and pending write of ``thread_id``; :meth:`delete_thread_keys` without values."""
        await self.delete_thread_keys(thread_id, None)

    async def delete_thread_keys(self, thread_id: str, values: RedisCheckpointValueStore | None) -> None:
        """Delete every key the saver, and ``values`` where given, hold for ``thread_id``, in one transaction.

        The keys are read first and watched, so a write that lands meanwhile makes the delete begin again: the
        thread leaves whole or stays whole. A thread still written to after ``_DELETE_ROUNDS`` rounds, or left with
        documents by a round that did not reduce them, raises :class:`CheckpointDeleteError`.
        """
        stored = encode_thread_name(thread_id)
        previous: int | None = None
        for _ in range(_DELETE_ROUNDS):
            if not await self._delete_whole(thread_id, stored, values):
                continue
            checkpoints, writes = await self._thread_documents(stored)
            remaining = checkpoints + writes
            if remaining == 0:
                return
            if previous is not None and remaining >= previous:
                raise CheckpointDeleteError(
                    f"checkpoint thread {thread_id!r} still holds {checkpoints} checkpoint(s) and {writes} write(s) "
                    "after a delete round that did not reduce them"
                )
            previous = remaining
        raise CheckpointDeleteError(
            f"checkpoint thread {thread_id!r} was written to during each of {_DELETE_ROUNDS} delete rounds"
        )

    async def _delete_whole(self, thread_id: str, stored: str, values: RedisCheckpointValueStore | None) -> bool:
        """One round: whether the thread's keys were read whole and deleted, no write having come between."""
        # A document written or moved between two pages of the read below is on none of them: the count tells.
        documents = sum(await self._thread_documents(stored))
        async with self._redis.pipeline(transaction=True) as pipeline:
            if values is not None:
                await pipeline.watch(values.written_key(thread_id), values.index_key(thread_id))
            pages = [page async for page in self.thread_key_pages(thread_id)]
            if values is not None:
                pages += [page async for page in values.thread_key_pages(thread_id)]
            keys = list(dict.fromkeys(key for page in pages for key in page))
            batches = [keys[start : start + _KEY_BATCH] for start in range(0, len(keys), _KEY_BATCH)]
            for batch in batches:
                await pipeline.watch(*batch)
            if documents != sum(key.startswith(_DOCUMENT_KEYS) for key in keys):
                return False
            cast("Pipeline", pipeline).multi()
            for batch in batches:
                pipeline.unlink(*batch)
            try:
                await pipeline.execute()
            except WatchError:
                return False
            return True

    async def aprune(
        self,
        thread_ids: Sequence[str],
        *,
        strategy: str = "keep_latest",
        keep_last: int | None = None,
        max_results: int = 10000,
    ) -> None:
        """Delete the older checkpoints of each of ``thread_ids``, in each of its namespaces."""
        stored = [encode_thread_name(thread_id) for thread_id in thread_ids]
        await super().aprune(stored, strategy=strategy, keep_last=keep_last, max_results=max_results)

    # -- below the public methods: the stored form of a thread's name ---------- #
    async def _thread_documents(self, stored: str) -> tuple[int, int]:
        """The number of checkpoint and pending-write documents the thread stored as ``stored`` holds."""
        query = CountQuery(filter_expression=Tag("thread_id") == to_storage_safe_id(stored))
        checkpoints = await self.checkpoints_index.query(query)
        writes = await self.checkpoint_writes_index.query(query)
        return cast("int", checkpoints), cast("int", writes)

    async def _document_pages(self, index: Any, stored: str) -> AsyncIterator[list[dict[str, Any]]]:
        thread = Tag("thread_id") == to_storage_safe_id(stored)
        query = FilterQuery(filter_expression=thread, return_fields=["checkpoint_ns", "checkpoint_id"])
        async for page in index.paginate(query, page_size=_THREAD_PAGE):
            yield page

    def _dump_metadata(self, metadata: CheckpointMetadata) -> str:
        _type, data = self.serde.dumps_metadata_typed(metadata)  # pyright: ignore[reportAttributeAccessIssue]
        return data.decode().replace("\\u0000", "")
