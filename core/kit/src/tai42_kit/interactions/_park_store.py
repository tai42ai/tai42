"""Where one consumer's park index keeps its keys: its namespace on its own Redis."""

from __future__ import annotations

import contextlib
import re
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from redis.asyncio import Redis as AsyncRedis

    from tai42_kit.clients.settings import RedisConnectionSettings

_NAMESPACE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_-]*(:[a-z][a-z0-9_-]*)*$")


class ParkStore:
    """One consumer's key namespace on its own Redis, and the name of every key the park index writes there."""

    def __init__(
        self,
        namespace: str,
        redis: RedisConnectionSettings,
        *,
        client: Callable[[], AbstractAsyncContextManager[AsyncRedis]] | None = None,
    ) -> None:
        """Bind the index to ``namespace`` on the Redis ``redis`` names.

        Args:
            namespace: The consumer's key namespace, e.g. ``"probe:park"``; lower-case segments
                joined by ``:``.
            redis: The consumer's Redis connection settings.
            client: A factory of a connected async client; defaults to the kit's pooled client for
                ``redis``.

        Raises:
            ValueError: ``namespace`` is not a valid key namespace.
        """
        if not _NAMESPACE_RE.fullmatch(namespace):
            raise ValueError(f"invalid park index namespace {namespace!r}")
        self.namespace = namespace
        self._redis = redis
        self._client_factory = client

    @property
    def reachable(self) -> bool:
        """Whether the index has a Redis to reach: a client given, or a URL its settings name."""
        return self._client_factory is not None or self._redis.redis_url is not None

    @contextlib.asynccontextmanager
    async def _client(self) -> AsyncIterator[AsyncRedis]:
        if self._client_factory is not None:
            async with self._client_factory() as client:
                yield client
            return
        from tai42_kit.clients import client_ctx
        from tai42_kit.clients.impl.redis import RedisClient

        async with client_ctx(RedisClient, self._redis) as client:
            yield client

    def entry_key(self, entry_id: str) -> str:
        """The key of the entry stored for ``entry_id``."""
        return f"{self.namespace}:{entry_id}"

    def barrier_key(self, thread_id: str, step: str) -> str:
        """The key of a step's barrier hash."""
        return f"{self.namespace}:step:{thread_id}:{step}"

    def lease_key(self, thread_id: str, step: str) -> str:
        """The key of a step's drive lease."""
        return f"{self.barrier_key(thread_id, step)}:claim"

    def resolution_key(self, thread_id: str, step: str) -> str:
        """The key of a resolved step's resolution record."""
        return f"{self.barrier_key(thread_id, step)}:resolution"

    def run_resolutions_key(self, thread_id: str) -> str:
        """The key of a thread's run-resolution index."""
        return f"{self.namespace}:run-resolutions:{thread_id}"

    def live_set_key(self, thread_id: str) -> str:
        """The key of a thread's set of steps whose barrier is live."""
        return f"{self.namespace}:live:{thread_id}"

    @property
    def waited_by_prefix(self) -> str:
        """What the key of every pointer from a waiter to the step it waits for starts with; its chain key follows."""
        return f"{self.namespace}:waited-by:"

    def waited_by_key(self, chain_key: str) -> str:
        """The key of the pointer to the step that lists the waiter parked on ``chain_key``."""
        return f"{self.waited_by_prefix}{chain_key}"
