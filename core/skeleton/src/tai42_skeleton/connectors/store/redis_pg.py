"""Redis-cached, Postgres-durable concrete :class:`ConnectorTokenStore`.

Postgres (table ``connector_connections``, defined in the skeleton init SQL) is
the durable source of truth; Redis is a hot cache in front of ``get``, the one
read it fronts: ``get`` reads Redis first and falls back to Postgres on a miss
(repopulating the cache); ``put`` commits to Postgres and then refreshes Redis.
The reads that serve a connection with its slot — ``usable_connections``,
``live_connections`` and ``live_connection`` — are each one Postgres read that
returns the rows with their ciphertext, so they never read the cache, which
holds no slot.

Single-namespace: each deployment owns its store, so ``connection_id`` (a uuid4)
is globally unique on its own and keys every record — Redis key ``rec:{cid}``,
Postgres primary key ``(connection_id)``.

The store treats the blob as opaque ciphertext — the AES-GCM boundary lives at
``tai42_skeleton.connectors.oauth.crypto``. Both Redis and Postgres hold
ciphertext only.

Cache coherence is fenced by a per-row monotonic ``cache_version``: every
durable write bumps it and returns the new value, and the Redis record carries
it alongside the blob. Both the ``put`` cache refresh and the cache-miss
read-populate apply their write ONLY when the incoming version is newer than the
cached one (an atomic set-if-newer in Lua). A reader that loaded an old snapshot
from Postgres therefore can never overwrite a newer entry a concurrent writer
already installed — the cache can never regress to a value older than the latest
durable write, so it never serves an expired token past a completed refresh. A
delete is the latest durable write too: it leaves a version-fenced tombstone (a
version-only marker, no blob) at the deleted version, so a read-populate that
loaded the row just before the delete cannot resurrect it into the cache.

If a ``get``/``put`` cache write itself fails after the durable commit, a stale
prior entry may still sit in Redis; the store then deletes the key so the next
read repopulates from Postgres, and if that delete also fails it logs LOUDLY (the
record could be served stale until its ``session_expires_at`` TTL elapses). A
``restore`` cache write-back that fails raises instead, after the durable commit.

The connection's slot (``connector_id``, ``owner``, ``visibility``, ``single``) is
persisted as plaintext columns to back the connector index the choice reads and the
two partial unique indexes that arbitrate a ``one`` connector's ``single`` records: one ``private`` connection per
``(connector_id, owner)`` and one ``shared`` connection per ``connector_id``. Every insert path — a create-only
insert or a plain upsert — writes them, and a compare-and-set writes the slot it is
given; a write that collides on an index raises :class:`ConnectionSlotTakenError` (the
durable authority for the connector's cardinality).

``session_expires_at`` (supplied by the caller, who can read the decrypted
record) is persisted as a column and is the durable dead-session bound: ``get``
and the live reads read only rows whose ``session_expires_at`` is null or still in the
future, so a connection idle past its session/refresh-token death stops serving
even from Postgres. The same column drives the Redis ``EXPIREAT`` so the cache
evicts around the same time; a cache-miss repopulates with the remaining lifetime
read back from Postgres.

Both backends are reached through the app-pooled ``PostgresClient`` /
``RedisClient`` so the connection pools are shared (same-DSN callers — token /
catalog / sources stores — share one Postgres pool) and closed centrally at app
shutdown.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, cast

from psycopg.errors import UniqueViolation
from tai42_contract.connectors.errors import ConnectorError, MalformedConnectionIdError
from tai42_contract.connectors.store import (
    ConnectionSlot,
    ConnectionSlotTakenError,
    ConnectorTokenStore,
    LiveConnection,
    SlotHolder,
)
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient, read_connection
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.db import component_store_settings

from tai42_skeleton.connectors.settings import connector_store_settings
from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.utils.redis_typing import eval_script

logger = logging.getLogger(__name__)

_BLOB_FIELD = b"blob"
_VER_FIELD = b"ver"

# Names of the two partial unique indexes that arbitrate a ``one`` connector's slots (see the
# skeleton init SQL). A write that trips one is a held slot, distinct from a ``connection_id``
# primary-key conflict.
_SLOT_INDEXES = frozenset({"connector_connections_private_slot", "connector_connections_shared_slot"})


def _slot_taken(exc: UniqueViolation, slot: ConnectionSlot) -> ConnectionSlotTakenError | None:
    """The held-slot error a unique violation on a slot index means; ``None`` for any other violation."""
    if getattr(exc.diag, "constraint_name", None) in _SLOT_INDEXES:
        return ConnectionSlotTakenError(slot)
    return None


# Version-fenced cache write: install the blob + version ONLY when the record is
# absent or the incoming version is newer than the cached one, then (re)apply the
# key's expiry — all in one atomic server-side step. A late read-populate holding
# an older version is a no-op, so the cache never regresses to a value older than
# the latest durable write.
#   KEYS[1] = record key
#   ARGV[1] = version field, ARGV[2] = blob field,
#   ARGV[3] = new blob, ARGV[4] = new version,
#   ARGV[5] = expireat unix-seconds, or "" for no expiry (persist)
_CACHE_SET_IF_NEWER_LUA = """
local curver = redis.call('HGET', KEYS[1], ARGV[1])
if curver == false or tonumber(curver) < tonumber(ARGV[4]) then
    redis.call('HSET', KEYS[1], ARGV[2], ARGV[3], ARGV[1], ARGV[4])
    if ARGV[5] == '' then
        redis.call('PERSIST', KEYS[1])
    else
        redis.call('EXPIREAT', KEYS[1], ARGV[5])
    end
    return 1
end
return 0
"""

# Seconds a delete tombstone lives in Redis. A tombstone only needs to outlast an
# in-flight ``get`` that loaded the row from Postgres just before the delete (a
# sub-second-to-seconds window); this margin covers a slow/retrying read while
# staying short enough that the tiny marker auto-cleans well before it matters.
_TOMBSTONE_TTL_SECONDS = 300

# Version-fenced delete tombstone: replace the record with a version-only marker
# (no blob) so a concurrent read-populate holding the just-deleted version cannot
# resurrect the entry. Unlike the set-if-newer write, the fence is ``<=``: the
# tombstone must overwrite an equal-version blob a racing ``get`` may have already
# installed, and connection ids are never reused so no legitimate write at this
# version can follow. A subsequent ``get`` finds no blob field → cache miss →
# Postgres (now empty) → ``None``.
#   KEYS[1] = record key
#   ARGV[1] = version field, ARGV[2] = deleted version,
#   ARGV[3] = expireat unix-seconds
_CACHE_TOMBSTONE_LUA = """
local curver = redis.call('HGET', KEYS[1], ARGV[1])
if curver == false or tonumber(curver) <= tonumber(ARGV[2]) then
    redis.call('DEL', KEYS[1])
    redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
    redis.call('EXPIREAT', KEYS[1], ARGV[3])
    return 1
end
return 0
"""


@dataclass(frozen=True)
class StoredConnection:
    """One durable connection row as stored: the ciphertext and its plaintext identity columns."""

    connection_id: str
    slot: ConnectionSlot
    encrypted_blob: bytes
    session_expires_at: datetime | None


@dataclass(frozen=True)
class RestoreRowResult:
    """What :meth:`RedisPgConnectorTokenStore.restore` did with one row, keyed by its canonical id."""

    connection_id: str
    outcome: Literal["created", "updated", "skipped_existing", "slot_taken"]


_ROW_COLUMNS = "connection_id, connector_id, owner, visibility, single, encrypted_blob, session_expires_at"
_LIVE_COLUMNS = "connection_id, owner, visibility, single, encrypted_blob"
_LIVE_SESSION = "(session_expires_at IS NULL OR session_expires_at > now())"


def _stored_from_row(row: tuple) -> StoredConnection:
    connection_id, connector_id, owner, visibility, single, blob, session_expires_at = row
    return StoredConnection(
        connection_id=str(connection_id),
        slot=ConnectionSlot(connector_id=connector_id, owner=owner, visibility=visibility, single=single),
        encrypted_blob=bytes(blob),
        session_expires_at=session_expires_at,
    )


def _live_from_row(row: tuple) -> LiveConnection:
    connection_id, owner, visibility, single, blob = row
    return LiveConnection(
        connection_id=str(connection_id), owner=owner, visibility=visibility, single=single, blob=bytes(blob)
    )


def _expireat_arg(session_expires_at: datetime | None) -> int | None:
    """Absolute unix-seconds for Redis ``EXPIREAT``, or ``None`` for no expiry."""
    if session_expires_at is None:
        return None
    if session_expires_at.tzinfo is None:
        session_expires_at = session_expires_at.replace(tzinfo=UTC)
    return int(session_expires_at.timestamp())


class RedisPgConnectorTokenStore(ConnectorTokenStore):
    """Redis-cached, Postgres-durable token store."""

    def __init__(self) -> None:
        """Load the connector-store settings and cache the Redis key prefix."""
        settings = connector_store_settings()
        self._settings = settings
        self._key_prefix = settings.key_prefix

    # -- key helpers ---------------------------------------------------------

    def _rec_key(self, connection_id: str) -> str:
        return f"{self._key_prefix}rec:{connection_id}"

    @staticmethod
    def _as_uuid(connection_id: str) -> uuid.UUID:
        try:
            return uuid.UUID(connection_id)
        except (ValueError, AttributeError, TypeError) as exc:
            raise MalformedConnectionIdError(f"connection_id is not a valid UUID: {connection_id!r}") from exc

    async def _cache_install(
        self,
        connection_id: str,
        blob: bytes,
        session_expires_at: datetime | None,
        version: int,
    ) -> None:
        """Version-fenced set-if-newer of ``blob`` at ``version`` (atomic Lua); a Redis failure raises.

        It installs ``blob`` + version only when the cached record is absent or older, so a stale
        late write-back cannot overwrite a cache entry a peer already moved forward.
        """
        expire_at = _expireat_arg(session_expires_at)
        async with client_ctx(RedisClient, self._settings.redis) as client:
            await eval_script(
                client,
                _CACHE_SET_IF_NEWER_LUA,
                1,
                self._rec_key(connection_id),
                _VER_FIELD,
                _BLOB_FIELD,
                blob,
                version,
                "" if expire_at is None else expire_at,
            )

    async def _cache_tombstone(self, connection_id: str, version: int) -> None:
        """Version-fenced tombstone at ``version`` (atomic Lua) for ``_TOMBSTONE_TTL_SECONDS``; Redis failures raise."""
        expire_at = int((datetime.now(UTC) + timedelta(seconds=_TOMBSTONE_TTL_SECONDS)).timestamp())
        async with client_ctx(RedisClient, self._settings.redis) as client:
            await eval_script(
                client,
                _CACHE_TOMBSTONE_LUA,
                1,
                self._rec_key(connection_id),
                _VER_FIELD,
                version,
                expire_at,
            )

    async def _cache_set(
        self,
        connection_id: str,
        blob: bytes,
        session_expires_at: datetime | None,
        version: int,
    ) -> None:
        """Version-fenced cache refresh after a durable commit, for the serving ``get``/``put`` paths.

        A Redis failure here would otherwise leave a stale prior entry in the
        cache; that must never mask an already-durable Postgres write, so we log
        a WARNING, then delete the key so the next ``get`` repopulates from
        Postgres. If that delete also fails, we log LOUDLY (ERROR) — the record
        may be served stale until its ``session_expires_at`` TTL elapses.
        """
        try:
            await self._cache_install(connection_id, blob, session_expires_at, version)
        except Exception:
            logger.warning(
                "RedisPgConnectorTokenStore: cache write failed for %s "
                "(durable write already committed) — invalidating the cache entry "
                "so the next read repopulates from Postgres",
                connection_id,
                exc_info=True,
            )
            await self._invalidate_after_failed_write(connection_id)

    async def _invalidate_after_failed_write(self, connection_id: str) -> None:
        """Drop a possibly-stale cache entry after a failed cache write.

        If the delete itself fails the entry may linger until its TTL, so log LOUDLY.
        """
        try:
            async with client_ctx(RedisClient, self._settings.redis) as client:
                await client.delete(self._rec_key(connection_id))
        except Exception:
            logger.error(
                "RedisPgConnectorTokenStore: cache write AND its invalidation both "
                "failed for %s — the cache may serve a stale record until its "
                "session TTL elapses",
                connection_id,
                exc_info=True,
            )

    # -- ConnectorTokenStore API ---------------------------------------------

    async def get(self, connection_id: str, *, include_expired: bool = False) -> bytes | None:
        """Return the connection's token blob, hot from Redis then durable from Postgres, or ``None``.

        ``include_expired`` widens the durable fallback to a lapsed-session record for the doors that reach one.
        """
        # 1) Redis hot path. A cached entry is only ever an unexpired record (its
        # key carries the session EXPIREAT, so an expired record has already been
        # evicted), so this hot hit is valid for both callers — include_expired
        # only needs to widen the durable fallback below.
        try:
            async with client_ctx(RedisClient, self._settings.redis) as client:
                # redis-py 7.x stubs type hget's field as ``str`` and its value as
                # ``str``; a bytes field is accepted and the undecoded value comes
                # back as bytes at runtime.
                blob = await cast(
                    "Awaitable[bytes | None]",
                    client.hget(self._rec_key(connection_id), _BLOB_FIELD),  # pyright: ignore[reportArgumentType]
                )
        except Exception:  # degrade to Postgres on cache error
            logger.warning(
                "RedisPgConnectorTokenStore: cache read failed for %s — falling back to Postgres",
                connection_id,
                exc_info=True,
            )
            blob = None
        if blob is not None:
            return bytes(blob)

        # 2) Postgres source of truth; repopulate cache (version-fenced) on hit.
        # The default read hides an expired record (serving reads / the live reads must
        # never surface a lapsed session); the doors that reach one (include_expired) drop that filter so
        # the disconnect, a slot claim's purge and the share's replacement can still load it.
        expiry_filter = "" if include_expired else f"AND {_LIVE_SESSION}"
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT encrypted_blob, session_expires_at, cache_version "
                "FROM connector_connections WHERE connection_id = %s " + expiry_filter,
                (self._as_uuid(connection_id),),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        blob, session_expires_at, version = bytes(row[0]), row[1], int(row[2])
        # Never repopulate the hot cache with an already-expired record loaded
        # solely for cleanup — its EXPIREAT is in the past (Redis would evict it
        # immediately) and no serving read may see it. An unexpired record (the
        # only kind the default filter yields) always repopulates.
        expire_epoch = _expireat_arg(session_expires_at)
        if expire_epoch is None or expire_epoch > int(datetime.now(UTC).timestamp()):
            await self._cache_set(connection_id, blob, session_expires_at, version)
        return blob

    async def put(
        self,
        connection_id: str,
        blob: bytes,
        *,
        create_only: bool = False,
        expected_blob: bytes | None = None,
        session_expires_at: datetime | None = None,
        slot: ConnectionSlot | None = None,
    ) -> bool:
        """Persist the connection's token ``blob`` durably, then refresh the cache; return whether it committed.

        ``create_only`` inserts only when absent; ``expected_blob`` makes it a compare-and-set that
        returns ``False`` on a miss (a peer rotated the record first).
        """
        blob, expected_blob = self._validate_put_args(blob, create_only, expected_blob, slot)
        conn_uuid = self._as_uuid(connection_id)

        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
            conn.cursor() as cur,
        ):
            if create_only:
                assert slot is not None  # noqa: S101 required for an insert by _validate_put_args
                version = await self._put_create_only(cur, conn_uuid, slot, blob, session_expires_at, connection_id)
            elif expected_blob is not None:
                version = await self._put_compare_and_set(cur, conn_uuid, blob, expected_blob, session_expires_at, slot)
                if version is None:
                    return False
            else:
                assert slot is not None  # noqa: S101 required for an insert by _validate_put_args
                version = await self._put_upsert(cur, conn_uuid, slot, blob, session_expires_at, connection_id)

        await self._cache_set(connection_id, blob, session_expires_at, version)
        return True

    @staticmethod
    def _validate_put_args(
        blob: bytes,
        create_only: bool,
        expected_blob: bytes | None,
        slot: ConnectionSlot | None,
    ) -> tuple[bytes, bytes | None]:
        """Validate and normalize the ``put`` arguments, returning the coerced ``blob`` and ``expected_blob``."""
        if not isinstance(blob, (bytes, bytearray)):
            raise TypeError("blob must be bytes")
        blob = bytes(blob)
        if create_only and expected_blob is not None:
            raise ValueError("put: create_only and expected_blob are mutually exclusive")
        if expected_blob is not None:
            expected_blob = bytes(expected_blob)
        # An INSERT path (create-only or plain upsert) writes the plaintext slot columns
        # that back the slot indexes, so the slot is required there. A compare-and-set
        # writes the slot it is given and keeps the stored one for ``None``.
        inserts = create_only or expected_blob is None
        if inserts and slot is None:
            raise ValueError("put: the slot is required for an insert (create-only or upsert)")
        return blob, expected_blob

    @staticmethod
    async def _put_create_only(cur, conn_uuid, slot, blob, session_expires_at, connection_id) -> int:
        """The create-only INSERT (ON CONFLICT DO NOTHING), returning the cache version.

        Raises ConnectionSlotTakenError on a held slot and ConnectorError when the record already exists.
        """
        try:
            await cur.execute(
                "INSERT INTO connector_connections "
                "(connection_id, connector_id, owner, visibility, single, encrypted_blob, session_expires_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (connection_id) DO NOTHING "
                "RETURNING cache_version",
                (conn_uuid, slot.connector_id, slot.owner, slot.visibility, slot.single, blob, session_expires_at),
            )
        except UniqueViolation as exc:
            # A connection_id conflict is caught by ON CONFLICT (returns no row); a
            # UniqueViolation that escapes is a slot index.
            taken = _slot_taken(exc, slot)
            if taken is not None:
                raise taken from exc
            raise
        row = await cur.fetchone()
        if row is None:
            raise ConnectorError(f"create-only put: record already exists for {connection_id}")
        return int(row[0])

    @staticmethod
    async def _put_compare_and_set(cur, conn_uuid, blob, expected_blob, session_expires_at, slot) -> int | None:
        """Atomic compare-and-set on the durable source of truth, bumping the version on commit.

        Commit only if the stored ciphertext still equals the blob the caller refreshed from. 0
        rows ⇒ a peer rotated it first (or it's gone) ⇒ CAS miss (``None``), caller lost. A given
        ``slot`` is written with it (a share or an unshare moves the record's visibility); a held
        slot raises ConnectionSlotTakenError.
        """
        if slot is None:
            statement = (
                "UPDATE connector_connections "
                "SET encrypted_blob = %s, "
                "    session_expires_at = %s, "
                "    cache_version = cache_version + 1, "
                "    updated_at = now() "
                "WHERE connection_id = %s "
                "  AND encrypted_blob = %s "
                "RETURNING cache_version"
            )
            params: tuple = (blob, session_expires_at, conn_uuid, expected_blob)
        else:
            statement = (
                "UPDATE connector_connections "
                "SET encrypted_blob = %s, "
                "    session_expires_at = %s, "
                "    connector_id = %s, owner = %s, visibility = %s, single = %s, "
                "    cache_version = cache_version + 1, "
                "    updated_at = now() "
                "WHERE connection_id = %s "
                "  AND encrypted_blob = %s "
                "RETURNING cache_version"
            )
            params = (
                blob,
                session_expires_at,
                slot.connector_id,
                slot.owner,
                slot.visibility,
                slot.single,
                conn_uuid,
                expected_blob,
            )
        try:
            await cur.execute(statement, params)
        except UniqueViolation as exc:
            taken = None if slot is None else _slot_taken(exc, slot)
            if taken is not None:
                raise taken from exc
            raise
        row = await cur.fetchone()
        if row is None:
            return None
        return int(row[0])

    @staticmethod
    async def _put_upsert(cur, conn_uuid, slot, blob, session_expires_at, connection_id) -> int:
        """The plain upsert (ON CONFLICT DO UPDATE), returning the cache version.

        It writes the slot on both branches (EXCLUDED.*), so an update overwrites the stored slot to
        match the incoming one; a slot index can therefore trip here too, surfaced as
        ConnectionSlotTakenError like the create-only path. Raises loudly if RETURNING yields no row.
        """
        try:
            await cur.execute(
                "INSERT INTO connector_connections "
                "(connection_id, connector_id, owner, visibility, single, encrypted_blob, session_expires_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (connection_id) DO UPDATE "
                "SET connector_id = EXCLUDED.connector_id, "
                "    owner = EXCLUDED.owner, "
                "    visibility = EXCLUDED.visibility, "
                "    single = EXCLUDED.single, "
                "    encrypted_blob = EXCLUDED.encrypted_blob, "
                "    session_expires_at = EXCLUDED.session_expires_at, "
                "    cache_version = connector_connections.cache_version + 1, "
                "    updated_at = now() "
                "RETURNING cache_version",
                (conn_uuid, slot.connector_id, slot.owner, slot.visibility, slot.single, blob, session_expires_at),
            )
        except UniqueViolation as exc:
            taken = _slot_taken(exc, slot)
            if taken is not None:
                raise taken from exc
            raise
        row = await cur.fetchone()
        if row is None:
            # An upsert with RETURNING always yields a row; a None here is
            # a broken driver/contract, not a normal outcome — fail loudly.
            raise ConnectorError(f"upsert put returned no cache_version for {connection_id}")
        return int(row[0])

    async def delete(self, connection_id: str) -> None:
        """Delete the connection's durable record, then version-fence-tombstone or drop its cache entry."""
        conn_uuid = self._as_uuid(connection_id)
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "DELETE FROM connector_connections WHERE connection_id = %s RETURNING cache_version",
                (conn_uuid,),
            )
            row = await cur.fetchone()
        deleted_version = int(row[0]) if row is not None else None

        # Clear the cache entry (best-effort — the PG delete is authoritative). A
        # plain ``DEL`` alone would race a concurrent read-populate: a ``get`` that
        # loaded the row from Postgres just before this delete could re-install it
        # afterwards and serve it until its TTL. When a row was actually deleted we
        # instead write a version-fenced tombstone at the deleted version, which
        # blocks that stale re-install; if nothing was deleted here there is no
        # version to fence and a plain key drop suffices.
        try:
            if deleted_version is None:
                async with client_ctx(RedisClient, self._settings.redis) as client:
                    await client.delete(self._rec_key(connection_id))
            else:
                await self._cache_tombstone(connection_id, deleted_version)
        except Exception:  # cache delete must never mask a commit
            # The durable delete stands; a lingering warm entry here is a
            # now-revoked token, so escalate exactly like a failed write-back —
            # try a plain key drop, and if that also fails log LOUDLY (ERROR).
            # A plain drop trades away the tombstone's resurrection fence, but
            # clearing a revoked token outweighs that.
            logger.warning(
                "RedisPgConnectorTokenStore: cache tombstone write failed for %s "
                "(durable delete already committed) — dropping the cache key so a "
                "revoked token is not served",
                connection_id,
                exc_info=True,
            )
            await self._invalidate_after_failed_write(connection_id)

    async def live_connections(self) -> list[LiveConnection]:
        """Every live row with its slot and ciphertext, sorted; one Postgres read that never touches the cache."""
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                f"SELECT {_LIVE_COLUMNS} FROM connector_connections "  # noqa: S608 constant column list and filter
                f"WHERE {_LIVE_SESSION} ORDER BY connection_id"
            )
            rows = await cur.fetchall()
        return [_live_from_row(row) for row in rows]

    async def live_connection(self, connection_id: str) -> LiveConnection | None:
        """The live row ``connection_id`` with its slot and ciphertext; one Postgres read, never the cache."""
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                f"SELECT {_LIVE_COLUMNS} FROM connector_connections "  # noqa: S608 constant column list and filter
                f"WHERE connection_id = %s AND {_LIVE_SESSION}",
                (self._as_uuid(connection_id),),
            )
            row = await cur.fetchone()
        return None if row is None else _live_from_row(row)

    async def usable_connections(self, connector_id: str, principal: str) -> list[LiveConnection]:
        """The principal's own private and every shared live row of ``connector_id``, with ciphertext.

        One read of Postgres over the connector index; never touches the cache.
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                f"SELECT {_LIVE_COLUMNS} FROM connector_connections "  # noqa: S608 constant column list and filter
                f"WHERE connector_id = %s AND (visibility = 'shared' OR owner = %s) AND {_LIVE_SESSION} "
                "ORDER BY connection_id",
                (connector_id, principal),
            )
            rows = await cur.fetchall()
        return [_live_from_row(row) for row in rows]

    async def slot_holder(self, slot: ConnectionSlot) -> SlotHolder | None:
        """The record holding ``slot``, lapsed or live, read over the slot's partial unique index."""
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            if slot.visibility == "private":
                await cur.execute(
                    "SELECT connection_id, session_expires_at <= now() FROM connector_connections "
                    "WHERE connector_id = %s AND single AND visibility = 'private' AND owner = %s",
                    (slot.connector_id, slot.owner),
                )
            else:
                await cur.execute(
                    "SELECT connection_id, session_expires_at <= now() FROM connector_connections "
                    "WHERE connector_id = %s AND single AND visibility = 'shared'",
                    (slot.connector_id,),
                )
            row = await cur.fetchone()
        return None if row is None else SlotHolder(connection_id=str(row[0]), lapsed=bool(row[1]))

    async def list_all_including_expired(self) -> list[StoredConnection]:
        """Every durable row, lapsed sessions included, ordered by ``connection_id``; never touches the cache."""
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                f"SELECT {_ROW_COLUMNS} FROM connector_connections ORDER BY connection_id"  # noqa: S608 a constant column list
            )
            rows = await cur.fetchall()
        return [_stored_from_row(row) for row in rows]

    async def reread(self, connection_id: str) -> StoredConnection | None:
        """The durable row as it stands now (no session-expiry filter), or ``None``; never touches the cache."""
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                f"SELECT {_ROW_COLUMNS} FROM connector_connections WHERE connection_id = %s",  # noqa: S608 a constant column list
                (self._as_uuid(connection_id),),
            )
            row = await cur.fetchone()
        return None if row is None else _stored_from_row(row)

    async def restore(self, records: Sequence[StoredConnection], *, overwrite: bool) -> list[RestoreRowResult]:
        """Write each record durably under its canonical id, then install its cache entry at the new version.

        One Postgres connection; each row runs in its own savepoint through the upsert, so a held
        slot (a slot index) is that row's ``slot_taken`` outcome while the
        rest restore, and any other database error aborts the restore. An existing row under
        ``overwrite=False`` is ``skipped_existing``: neither it nor its cache entry is touched.

        After the commit every written row's cache entry moves to the row's new ``cache_version``:
        an unexpired row through the set-if-newer write, an expired one through the tombstone (a
        past ``EXPIREAT`` would drop the key and let a stale read-populate re-install the old
        blob). Both are version-fenced, so a read-populate holding the pre-restore version is a
        no-op before or after. A Redis failure here raises — the durable rows stand.
        """
        canonical = [(str(self._as_uuid(record.connection_id)), record) for record in records]
        results: list[RestoreRowResult] = []
        written: list[tuple[str, StoredConnection, int]] = []
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT connection_id FROM connector_connections WHERE connection_id = ANY(%s)",
                ([uuid.UUID(cid) for cid, _ in canonical],),
            )
            existing = {str(row[0]) for row in await cur.fetchall()}
            for cid, record in canonical:
                if cid in existing and not overwrite:
                    results.append(RestoreRowResult(connection_id=cid, outcome="skipped_existing"))
                    continue
                try:
                    async with conn.transaction():
                        version = await self._put_upsert(
                            cur, uuid.UUID(cid), record.slot, record.encrypted_blob, record.session_expires_at, cid
                        )
                except ConnectionSlotTakenError:
                    results.append(RestoreRowResult(connection_id=cid, outcome="slot_taken"))
                    continue
                results.append(RestoreRowResult(connection_id=cid, outcome="updated" if cid in existing else "created"))
                written.append((cid, record, version))

        now_epoch = int(datetime.now(UTC).timestamp())
        for cid, record, version in written:
            expire_epoch = _expireat_arg(record.session_expires_at)
            if expire_epoch is None or expire_epoch > now_epoch:
                await self._cache_install(cid, record.encrypted_blob, record.session_expires_at, version)
            else:
                await self._cache_tombstone(cid, version)
        return results
