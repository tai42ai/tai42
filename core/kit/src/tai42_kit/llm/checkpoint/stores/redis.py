"""The ``redis`` checkpoint store: the kit's Redis saver over clients the kit builds, threads kept by key TTL.

The saver stores each checkpoint as one JSON document with its channel values inline, so a store
that copies every channel into every checkpoint. Every key a write stamps carries the thread's
waiting retention as its TTL; a thread whose owner declared another waiting is written through a
saver with that TTL, and a thread kept for a longer wait has every key's TTL lengthened. The
finished-thread ledger is a sorted set on the same server, the shared values are keys with the same
TTL, and the store-format marker is one key.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast, override
from urllib.parse import parse_qs, urlsplit

from tai42_kit.clients.redis_text import redis_key_text, redis_text
from tai42_kit.clients.settings import RedisConnectionSettings
from tai42_kit.llm.checkpoint.ledger import FinishedThreadLedger, as_utc
from tai42_kit.llm.checkpoint.providers import CheckpointProvider, CheckpointProviderFacts, register_checkpoint_provider
from tai42_kit.llm.checkpoint.store_format import generation_marker
from tai42_kit.llm.checkpoint.value_store import StoredBlob
from tai42_kit.llm.checkpoint.write import CheckpointWrite
from tai42_kit.llm.settings import llm_checkpoint_connection_options, llm_provider_settings
from tai42_kit.settings import NotConfiguredError, not_configured_message

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
    from datetime import datetime

    from langgraph.checkpoint.base import BaseCheckpointSaver, ChannelVersions, Checkpoint
    from pydantic_settings import BaseSettings
    from redis.asyncio import Redis as AsyncRedis

    from tai42_kit.llm.checkpoint.checkpoint import CheckpointResource
    from tai42_kit.llm.checkpoint.envelope import CheckpointCodec
    from tai42_kit.llm.checkpoint.redis_saver import GuardedAsyncRedisSaver
    from tai42_kit.llm.checkpoint.redis_values import RedisJsonValueEncoding
    from tai42_kit.llm.checkpoint.retention import ThreadRetention
    from tai42_kit.llm.checkpoint.value_store import CheckpointValueStore

logger = logging.getLogger(__name__)

# Resolution order: the conn string first, then the base Redis namespace. The saver needs a
# module-capable Redis, so the message also names the module requirement a plain Redis can't meet.
REDIS_CHECKPOINT_NOT_CONFIGURED_MESSAGE: Final = (
    not_configured_message(
        "the Redis checkpoint",
        "LLM_PROVIDER_CHECKPOINT_CONN_STRING",
        "the base Redis URL REDIS_URL / TAI_DEFAULT_REDIS_URL",
    )
    + " The target Redis must provide the JSON and search modules (RedisJSON +"
    + " RediSearch); a plain Redis fails mid-run on FT.* commands."
)

# The key holding the store's format generation.
REDIS_FORMAT_KEY: Final = "tai42:checkpoint:format"

# The sorted set of finished threads (member = thread id, score = epoch seconds of the due time).
REDIS_FINISHED_THREADS_KEY: Final = "tai42:checkpoint:finished"

REDIS_VALUE_KEY_PREFIX: Final = "tai42:checkpoint:value:"
REDIS_VALUE_INDEX_PREFIX: Final = "tai42:checkpoint:values:"
# Written, never kept: a write of a thread touches it, and a delete of the thread that watches it begins again.
REDIS_THREAD_WRITTEN_PREFIX: Final = "tai42:checkpoint:written:"

# Digests per command or pipeline over a thread's values.
_DIGEST_BATCH: Final = 500

# The search indexes a saver's set-up creates: the checkpoints' and their writes'.
_INDEXES: Final = 2


@dataclass(frozen=True)
class RedisHandle:
    """What the Redis store's savers are built on: the store's own saver and the two clients the kit built."""

    saver: GuardedAsyncRedisSaver
    client: AsyncRedis
    #: The RESP3 client the savers search through.
    search_client: AsyncRedis


class RedisFinishedThreadLedger(FinishedThreadLedger):
    """The ledger of a Redis checkpoint store: a sorted set on the kit's own client.

    A thread's waiting retention is the TTL its saver stamps on every key it writes, so ``start``
    records no declaration and ``declared_waiting`` knows none. Each mark re-arms the set's expiry to
    the platform's waiting retention, the longest any thread lives: the threads it names expire on
    their own key TTL within that horizon, so with no sweep ever scheduled the set outlives its
    newest mark by at most that horizon.
    """

    def __init__(self, client: AsyncRedis) -> None:
        """``client``: the Redis client the kit built for the checkpoint saver."""
        self._client = client

    @override
    async def start(self, thread_ids: Sequence[str], retention: ThreadRetention | None) -> None:
        """Remove the finished marks of ``thread_ids``."""
        await self.forget(thread_ids)

    async def mark(self, thread_ids: Sequence[str], due_at: datetime) -> None:
        """Record ``thread_ids`` as finished, due at ``due_at``."""
        score = as_utc(due_at).timestamp()
        if not thread_ids:
            # ZADD takes at least one member.
            return
        ttl_seconds = llm_provider_settings().checkpoint_retention_waiting_minutes * 60
        pipeline = self._client.pipeline(transaction=True)
        pipeline.zadd(REDIS_FINISHED_THREADS_KEY, dict.fromkeys(thread_ids, score))
        pipeline.expire(REDIS_FINISHED_THREADS_KEY, ttl_seconds)
        await pipeline.execute()

    async def finished_before(self, cutoff: datetime, limit: int) -> list[str]:
        """Up to ``limit`` thread ids due at or before ``cutoff``, earliest first."""
        members = await self._client.zrangebyscore(
            REDIS_FINISHED_THREADS_KEY, "-inf", as_utc(cutoff).timestamp(), start=0, num=limit
        )
        return [redis_text(member) for member in members]

    async def forget(self, thread_ids: Sequence[str]) -> None:
        """Remove ``thread_ids`` from the ledger."""
        if not thread_ids:
            # ZREM takes at least one member.
            return
        await self._client.zrem(REDIS_FINISHED_THREADS_KEY, *thread_ids)

    @override
    async def declared_waiting(self, thread_ids: Sequence[str]) -> dict[str, int]:
        """Always empty: the waiting retention lives on the thread's own keys."""
        return {}

    @override
    async def stale_threads(self, saver: BaseCheckpointSaver, *, now: datetime, default_minutes: int) -> list[str]:
        """Always empty: every key a write stamps carries the thread's waiting retention as its TTL.

        So a thread past its waiting horizon remains in this store only where it was kept for a longer wait.
        """
        as_utc(now)
        return []


def _record(blob: StoredBlob) -> bytes:
    return blob.type.encode() + b"\n" + blob.data


def _blob(raw: Any, key: str) -> StoredBlob:
    from tai42_kit.llm.checkpoint.errors import CheckpointSerializationError

    if not isinstance(raw, bytes):
        raise CheckpointSerializationError(f"checkpoint value key {key} holds {type(raw).__name__}, not bytes")
    type_, separator, data = raw.partition(b"\n")
    if not separator:
        raise CheckpointSerializationError(f"checkpoint value key {key} holds no type tag")
    return StoredBlob(type_.decode(), data)


class RedisCheckpointValueStore:
    """Values as Redis keys with a waiting retention as their TTL, and a per-thread index set of digests."""

    def __init__(self, client: AsyncRedis, ttl_seconds: int | None) -> None:
        """Store through ``client``; every key a write stamps carries ``ttl_seconds`` (``None``: no expiry)."""
        from langgraph.checkpoint.redis.util import to_storage_safe_id

        self._client = client
        self._ttl = ttl_seconds
        self._safe_id = to_storage_safe_id

    def _tag(self, thread_id: str) -> str:
        # The braces are a cluster hash tag: a thread's values and its index share one slot.
        return "{" + self._safe_id(thread_id) + "}"

    def value_key(self, thread_id: str, digest: str) -> str:
        """The key holding ``digest`` of ``thread_id``."""
        return f"{REDIS_VALUE_KEY_PREFIX}{self._tag(thread_id)}:{digest}"

    def index_key(self, thread_id: str) -> str:
        """The set listing the digests ``thread_id`` holds."""
        return f"{REDIS_VALUE_INDEX_PREFIX}{self._tag(thread_id)}"

    def written_key(self, thread_id: str) -> str:
        """The key a write of ``thread_id`` touches."""
        return f"{REDIS_THREAD_WRITTEN_PREFIX}{self._tag(thread_id)}"

    async def touch(self, thread_id: str, digests: Collection[str]) -> set[str]:
        """Re-arm each held digest's TTL and the index's, shortening none; one round trip.

        It is one act, and a delete of the thread at work meanwhile begins again.
        """
        ordered = list(digests)
        pipeline = self._client.pipeline(transaction=True)
        for digest in ordered:
            pipeline.exists(self.value_key(thread_id, digest))
        written = self.written_key(thread_id)
        pipeline.set(written, b"")
        pipeline.delete(written)
        if self._ttl is not None:
            for digest in ordered:
                pipeline.expire(self.value_key(thread_id, digest), self._ttl, gt=True)
            pipeline.expire(self.index_key(thread_id), self._ttl, gt=True)
        results = await pipeline.execute()
        return {digest for digest, held in zip(ordered, results, strict=False) if not held}

    async def put(self, thread_id: str, blobs: Mapping[str, StoredBlob]) -> None:
        """Store every blob with the TTL and add its digest to the index, shortening no life; one round trip."""
        if not blobs:
            return
        index = self.index_key(thread_id)
        pipeline = self._client.pipeline(transaction=False)
        for digest, blob in blobs.items():
            key = self.value_key(thread_id, digest)
            if self._ttl is None:
                pipeline.set(key, _record(blob))
            else:
                # A digest names its bytes, so a value held already needs only its life.
                pipeline.set(key, _record(blob), ex=self._ttl, nx=True)
                pipeline.expire(key, self._ttl, gt=True)
        pipeline.sadd(index, *blobs)
        if self._ttl is not None:
            # NX gives a new index its life, GT lengthens a held one's.
            pipeline.expire(index, self._ttl, nx=True)
            pipeline.expire(index, self._ttl, gt=True)
        await pipeline.execute()

    async def get(self, thread_id: str, digests: Collection[str]) -> dict[str, StoredBlob]:
        """The held blobs among ``digests``; one ``MGET``."""
        ordered = list(digests)
        if not ordered:
            return {}
        keys = [self.value_key(thread_id, digest) for digest in ordered]
        raws = await self._client.mget(keys)
        return {
            digest: _blob(raw, key) for digest, key, raw in zip(ordered, keys, raws, strict=True) if raw is not None
        }

    async def held_digests(self, thread_id: str) -> set[str]:
        """Every digest the thread's index lists."""
        members = await cast("Awaitable[set[Any]]", self._client.smembers(self.index_key(thread_id)))
        return {redis_text(member) for member in members}

    async def thread_key_pages(self, thread_id: str) -> AsyncIterator[list[str]]:
        """Every key the store holds for ``thread_id``, in pages: the index and the values it lists."""
        yield [self.index_key(thread_id)]
        digests = sorted(await self.held_digests(thread_id))
        for start in range(0, len(digests), _DIGEST_BATCH):
            yield [self.value_key(thread_id, digest) for digest in digests[start : start + _DIGEST_BATCH]]

    async def delete_thread(self, thread_id: str) -> None:
        """Delete every value the index lists, then the index, the thread's checkpoints apart."""
        index = self.index_key(thread_id)
        digests = sorted(await self.held_digests(thread_id))
        for start in range(0, len(digests), _DIGEST_BATCH):
            batch = digests[start : start + _DIGEST_BATCH]
            await self._client.delete(*(self.value_key(thread_id, digest) for digest in batch))
        await self._client.delete(index)


def _refuse_contradicting_options(url: str, setting: str) -> None:
    """Refuse an address, ``setting``'s, with an option the store cannot work under; the message names the option.

    An option of the address goes over what the store asks its client for. The store searches over RESP3 and reads
    bytes, and any ``decode_responses`` an address gives, being text, turns decoding on.
    """
    given = parse_qs(urlsplit(url).query)
    contradicting = ["decode_responses"] if "decode_responses" in given else []
    if given.get("protocol", ["3"])[0] != "3":
        contradicting.append("protocol")
    if contradicting:
        raise ValueError(
            f"the redis checkpoint store's address ({setting}) carries the option {contradicting[0]!r}, which "
            "contradicts what the store needs of its connection; remove the option from the address"
        )


def _ttl_config(waiting_minutes: int) -> dict[str, Any]:
    # Every key a write stamps carries the waiting retention, and a read never re-arms it: each
    # key lives that long after its own last write. A park keeps the whole thread, every key of
    # it, for as long as its ask can be answered.
    return {"default_ttl": waiting_minutes, "refresh_on_read": False}


async def _setup(saver: Any) -> None:
    """Set ``saver`` up whole, also where another process sets the same store up at this moment.

    A set-up that finds an index created since it looked is refused and stops short of what follows the index. The
    index is there from then on, so each one can refuse once, and a set-up begun again goes past it.
    """
    for _ in range(_INDEXES):
        try:
            await saver.asetup()
        except Exception as e:
            if "already exists" not in str(e).lower():
                raise
            logger.info("another process is setting the Redis checkpoint store up; setting it up again: %s", e)
        else:
            return
    await saver.asetup()


@register_checkpoint_provider
class RedisCheckpointProvider(CheckpointProvider):
    """The kit's Redis saver (LangGraph's ``AsyncRedisSaver``) over clients the kit builds and injects."""

    name: ClassVar[str] = "redis"
    facts: ClassVar[CheckpointProviderFacts] = CheckpointProviderFacts(
        durable=True, retention="native_ttl", channel_storage="per_checkpoint"
    )
    default_connection: ClassVar[type[BaseSettings] | None] = RedisConnectionSettings

    async def open(self, conn_string: str | None) -> tuple[CheckpointResource, Callable[[], Awaitable[None]]]:
        """Build the clients, the saver stamping the platform's waiting retention, and set up its indexes.

        An address whose options ask for a protocol or a decoding the store cannot use is refused, the option named.
        ``None`` opens the base Redis namespace (its retry and timeouts included); with none
        configured it raises :data:`REDIS_CHECKPOINT_NOT_CONFIGURED_MESSAGE`. A set conn string is
        the whole identity, with the retry and timeouts of ``LLM_PROVIDER_CHECKPOINT_*``.
        """
        kwargs: dict[str, Any]
        label: str | None
        if conn_string is None:
            # The base Redis namespace, its retry and timeouts included.
            kwargs = {**RedisConnectionSettings().client_kwargs(), "decode_responses": False}
            label = None
        else:
            # The conn string is the whole identity; the behaviour is the checkpointer's own namespace.
            kwargs = {
                "url": conn_string,
                "decode_responses": False,
                **llm_checkpoint_connection_options().connection_options(),
            }
            label = "LLM_PROVIDER_CHECKPOINT_CONN_STRING"
        if kwargs["url"] is None:
            raise NotConfiguredError(REDIS_CHECKPOINT_NOT_CONFIGURED_MESSAGE)
        _refuse_contradicting_options(kwargs["url"], label or "the base Redis URL")

        from tai42_kit.clients.impl.redis import async_redis_from_url, redis_from_url_kwargs
        from tai42_kit.llm.checkpoint import redis_saver
        from tai42_kit.llm.checkpoint.checkpoint import CheckpointResource

        waiting = llm_provider_settings().checkpoint_retention_waiting_minutes
        # The clients are injected, never left to the saver: handed a URL, the saver builds its own
        # client, marks itself the owner, and its teardown then clears the redisvl search indexes'
        # client reference — after which those indexes re-resolve a connection from the BARE
        # ``REDIS_URL`` environment variable, blind to the URL resolved above. Injecting the client
        # keeps the saver a non-owner, so that fallback is unreachable. ``connection_args`` is not
        # passed: the saver consults it only while building a client of its own.
        connection = redis_from_url_kwargs(kwargs, label=label)
        client = async_redis_from_url(**connection)
        search_client = async_redis_from_url(**connection, protocol=3)
        saver = redis_saver.GuardedAsyncRedisSaver(
            redis_client=client, search_client=search_client, ttl=_ttl_config(waiting)
        )

        async def close() -> None:
            # The kit built the clients, so the kit closes them. The saver's teardown runs first — for a
            # non-owner it releases nothing — and each client closes even if what ran before it raises.
            try:
                await saver.__aexit__(None, None, None)
            finally:
                try:
                    await search_client.aclose()
                finally:
                    await client.aclose()

        try:
            await _setup(saver)
        except BaseException:
            # No cleanup function is returned on this path: release the saver and the clients.
            await close()
            raise
        resource = CheckpointResource(
            self.name,
            RedisHandle(saver, client, search_client),
            RedisFinishedThreadLedger(client),
            RedisCheckpointValueStore(client, waiting * 60),
        )
        return resource, close

    def saver(self, resource: CheckpointResource) -> BaseCheckpointSaver:
        """The store's own saver."""
        return resource.handle.saver

    async def saver_with_waiting(
        self, resource: CheckpointResource, waiting_minutes: int
    ) -> tuple[BaseCheckpointSaver, CheckpointValueStore]:
        """A saver and a value store of the store's key space, their writes carrying ``waiting_minutes``.

        They use the store's clients and own neither: the resource's cleanup closes both.
        """
        from tai42_kit.llm.checkpoint import redis_saver

        client = resource.handle.client
        view = redis_saver.GuardedAsyncRedisSaver(
            redis_client=client, search_client=resource.handle.search_client, ttl=_ttl_config(waiting_minutes)
        )
        await _setup(view)
        return view, RedisCheckpointValueStore(client, waiting_minutes * 60)

    def check_thread_name(self, name: str) -> None:
        """Raise :class:`~tai42_kit.llm.checkpoint.redis_thread_name.CheckpointThreadNameError` for a name too long."""
        from tai42_kit.llm.checkpoint.redis_thread_name import encode_thread_name_for_write

        encode_thread_name_for_write(name)

    async def keep_thread(self, resource: CheckpointResource, thread_id: str, until: datetime) -> None:
        """``EXPIREAT … GT`` on every key the saver and the value store hold for ``thread_id``."""
        client = resource.handle.client
        at = math.ceil(until.timestamp())
        for pages in (
            resource.handle.saver.thread_key_pages(thread_id),
            cast("RedisCheckpointValueStore", resource.values).thread_key_pages(thread_id),
        ):
            async for keys in pages:
                pipeline = client.pipeline(transaction=False)
                for key in keys:
                    pipeline.expireat(key, at, gt=True)
                await pipeline.execute()

    @override
    def serializer(
        self, saver: BaseCheckpointSaver, compress_threshold: int | None
    ) -> tuple[Any, CheckpointCodec | None]:
        """The faithful JSON serializer and codec: the library's JSON degrades most Python values."""
        from tai42_kit.llm.checkpoint.codec import FaithfulRedisSerializer
        from tai42_kit.llm.checkpoint.redis_codec import RedisFaithfulCodec

        return FaithfulRedisSerializer(), RedisFaithfulCodec(compress_threshold)

    @override
    def value_encoding(self, saver: BaseCheckpointSaver, compress_threshold: int | None) -> RedisJsonValueEncoding:
        """The faithful JSON text, compressed above ``compress_threshold``."""
        from tai42_kit.llm.checkpoint.codec import FaithfulRedisSerializer
        from tai42_kit.llm.checkpoint.redis_values import RedisJsonValueEncoding

        return RedisJsonValueEncoding(FaithfulRedisSerializer(), compress_threshold)

    async def prepare_checkpoint(
        self, write: CheckpointWrite, checkpoint: Checkpoint, new_versions: ChannelVersions
    ) -> tuple[Checkpoint, ChannelVersions]:
        """The checkpoint encoded once as the saver's document text, unchanged channels reused from the parent's."""
        from tai42_kit.llm.checkpoint import redis_values

        return cast("Checkpoint", await redis_values.prepare_checkpoint(write, checkpoint, new_versions)), new_versions

    async def prepare_writes(
        self, write: CheckpointWrite, writes: Sequence[tuple[str, Any]]
    ) -> Sequence[tuple[str, Any]]:
        """Each write encoded once as the saver's JSON text."""
        from tai42_kit.llm.checkpoint import redis_values

        return await redis_values.prepare_writes(write, writes)

    async def save[T](self, write: CheckpointWrite, land: Callable[[BaseCheckpointSaver], Awaitable[T]]) -> T:
        """The saver's write, then its values looked at again.

        The preparation stored the values. A delete that read the thread before the write landed took them without
        the checkpoint, so those taken are stored again; one still at work begins again and takes both.
        """
        try:
            landed = await land(write.saver)
        except asyncio.CancelledError:
            # The saver leaves a checkpoint of a cancelled write. The caller is told of the cancellation alone.
            try:
                await self._hold(write)
            except Exception as error:
                logger.warning(
                    "the save of checkpoint thread %r was cancelled, and looking at its values again failed: %r",
                    write.thread_id,
                    error,
                )
            raise
        await self._hold(write)
        return landed

    async def _hold(self, write: CheckpointWrite) -> None:
        while await write.put_missing():
            # Another delete may have run since the look.
            pass

    async def delete_thread(self, saver: BaseCheckpointSaver, values: CheckpointValueStore, thread_id: str) -> None:
        """Every key of the thread, its values' among them, in one Redis transaction."""
        await cast("GuardedAsyncRedisSaver", saver).delete_thread_keys(
            thread_id, cast("RedisCheckpointValueStore", values)
        )

    async def recorded_generation(self, resource: CheckpointResource) -> int | None:
        """The generation the marker key holds; a marker that is not a number raises."""
        return generation_marker(await redis_key_text(resource.handle.client, REDIS_FORMAT_KEY))

    async def record_generation(self, resource: CheckpointResource, generation: int) -> None:
        """Set the marker key unless it is set."""
        await resource.handle.client.set(REDIS_FORMAT_KEY, str(generation), nx=True)

    async def holds_checkpoints(self, resource: CheckpointResource) -> bool:
        """Whether the saver's checkpoint index lists a document."""
        info = await resource.handle.saver.checkpoints_index.info()
        return int(info["num_docs"]) != 0
