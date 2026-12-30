"""The Redis cache in front of the stored connections, fenced by each row's version.

An entry is the whole connection: its facts and its session's end readable, its secrets the
sealed blob as stored. It carries the row's ``cache_version``, and a write applies only where
the incoming version is newer than the cached one (an atomic set-if-newer in Lua), so a reader
that loaded an old snapshot from Postgres never overwrites what a concurrent writer installed.
A deleted row leaves a version-only tombstone, so a read-populate that loaded it just before
cannot bring it back.

A cache write that fails after the durable commit leaves the older entry in place, which every
process then serves: an entry therefore lives :data:`CACHE_TTL_SECONDS` at most, whatever its
session's end, and a compare-and-set lost by a writer that read it drops it.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import cast

from tai42_contract.connectors.models import ConnectionFacts
from tai42_contract.connectors.store import StoredConnection
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.connectors.settings import ConnectorStoreSettings
from tai42_skeleton.utils.redis_typing import eval_script

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 60

# A tombstone only needs to outlast a read that loaded the row from Postgres just before the
# delete (sub-second to seconds); the margin covers a slow or retrying one.
TOMBSTONE_TTL_SECONDS = 300

_VER_FIELD = "ver"
_BLOB_FIELD = "blob"
_FACTS_FIELD = "facts"
_SESSION_FIELD = "session"

#   KEYS[1] = entry key
#   ARGV[1] = new version, ARGV[2] = blob, ARGV[3] = facts, ARGV[4] = session end,
#   ARGV[5] = expireat unix-seconds
_SET_IF_NEWER_LUA = f"""
local curver = redis.call('HGET', KEYS[1], '{_VER_FIELD}')
if curver == false or tonumber(curver) < tonumber(ARGV[1]) then
    redis.call('HSET', KEYS[1], '{_VER_FIELD}', ARGV[1], '{_BLOB_FIELD}', ARGV[2],
        '{_FACTS_FIELD}', ARGV[3], '{_SESSION_FIELD}', ARGV[4])
    redis.call('EXPIREAT', KEYS[1], ARGV[5])
    return 1
end
return 0
"""

# The fence is ``<=``: the tombstone overwrites an entry a racing read installed at the deleted
# row's own version, and no write at that version can follow.
#   KEYS[1] = entry key
#   ARGV[1] = deleted version, ARGV[2] = expireat unix-seconds
_TOMBSTONE_LUA = f"""
local curver = redis.call('HGET', KEYS[1], '{_VER_FIELD}')
if curver == false or tonumber(curver) <= tonumber(ARGV[1]) then
    redis.call('DEL', KEYS[1])
    redis.call('HSET', KEYS[1], '{_VER_FIELD}', ARGV[1])
    redis.call('EXPIREAT', KEYS[1], ARGV[2])
    return 1
end
return 0
"""

# Only the entry that served the given blob goes: a tombstone or a newer entry stays.
#   KEYS[1] = entry key, ARGV[1] = the blob served
_DROP_IF_BLOB_LUA = f"""
if redis.call('HGET', KEYS[1], '{_BLOB_FIELD}') == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


def _in_seconds(seconds: int) -> int:
    return int((datetime.now(UTC) + timedelta(seconds=seconds)).timestamp())


class ConnectionCache:
    """The cached connections, each under its canonical ``connection_id``."""

    def __init__(self, settings: ConnectorStoreSettings) -> None:
        """Reach the Redis of ``settings``, under its key prefix."""
        self._redis = settings.redis
        self._key_prefix = settings.key_prefix

    def key(self, connection_id: str) -> str:
        """The Redis key of the entry of ``connection_id``."""
        return f"{self._key_prefix}rec:{connection_id}"

    async def read(self, connection_id: str) -> StoredConnection | None:
        """The cached connection; ``None`` where none is cached, or where Redis does not answer (logged)."""
        fields = [_BLOB_FIELD, _FACTS_FIELD, _SESSION_FIELD]
        try:
            async with client_ctx(RedisClient, self._redis) as client:
                blob, facts, session = await cast(
                    "Awaitable[list[bytes | None]]", client.hmget(self.key(connection_id), fields)
                )
        except Exception:  # Postgres answers in its place
            logger.warning(
                "connectors: cache read of connection %s failed; reading it from Postgres", connection_id, exc_info=True
            )
            return None
        if blob is None or facts is None or session is None:
            return None
        return StoredConnection(
            facts=ConnectionFacts.model_validate_json(facts),
            blob=bytes(blob),
            session_expires_at=datetime.fromisoformat(session.decode()) if session else None,
        )

    async def install(self, connection: StoredConnection, version: int) -> None:
        """Install the row written or read at ``version`` where nothing newer is cached; a Redis failure raises.

        A row whose session has lapsed leaves a tombstone at ``version`` in place of an entry.
        """
        connection_id = connection.facts.connection_id
        session = connection.session_expires_at
        if session is not None and session <= datetime.now(UTC):
            await self.tombstone(connection_id, version)
            return
        expire_at = _in_seconds(CACHE_TTL_SECONDS)
        if session is not None:
            expire_at = min(expire_at, int(session.timestamp()))
        async with client_ctx(RedisClient, self._redis) as client:
            await eval_script(
                client,
                _SET_IF_NEWER_LUA,
                1,
                self.key(connection_id),
                version,
                connection.blob,
                connection.facts.model_dump_json(),
                "" if session is None else session.isoformat(),
                expire_at,
            )

    async def tombstone(self, connection_id: str, version: int) -> None:
        """Mark the row deleted at ``version``; a Redis failure raises."""
        async with client_ctx(RedisClient, self._redis) as client:
            await eval_script(
                client, _TOMBSTONE_LUA, 1, self.key(connection_id), version, _in_seconds(TOMBSTONE_TTL_SECONDS)
            )

    async def install_committed(self, connection: StoredConnection, version: int) -> None:
        """:meth:`install`, for a row whose durable write or read stands whatever the cache answers."""
        try:
            await self.install(connection, version)
        except Exception:
            await self._drop_after_failure(connection.facts.connection_id)

    async def tombstone_committed(self, connection_id: str, version: int) -> None:
        """:meth:`tombstone`, for a row whose durable delete stands whatever the cache answers."""
        try:
            await self.tombstone(connection_id, version)
        except Exception:
            await self._drop_after_failure(connection_id)

    async def drop(self, connection_id: str) -> None:
        """Drop the entry, whatever it holds; a Redis failure is logged."""
        try:
            async with client_ctx(RedisClient, self._redis) as client:
                await client.delete(self.key(connection_id))
        except Exception:
            self._log_stale(connection_id)

    async def drop_served(self, connection_id: str, blob: bytes) -> None:
        """Drop the entry where it still serves ``blob``, which the stored row no longer holds."""
        try:
            async with client_ctx(RedisClient, self._redis) as client:
                await eval_script(client, _DROP_IF_BLOB_LUA, 1, self.key(connection_id), blob)
        except Exception:
            self._log_stale(connection_id)

    async def _drop_after_failure(self, connection_id: str) -> None:
        logger.warning(
            "connectors: cache write of connection %s failed after its durable write; dropping its entry",
            connection_id,
            exc_info=True,
        )
        await self.drop(connection_id)

    @staticmethod
    def _log_stale(connection_id: str) -> None:
        logger.error(
            "connectors: the cached entry of connection %s could not be dropped; it may be served stale for %d seconds",
            connection_id,
            CACHE_TTL_SECONDS,
            exc_info=True,
        )
