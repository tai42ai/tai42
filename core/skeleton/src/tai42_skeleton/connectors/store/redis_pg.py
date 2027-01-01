"""Redis-cached, Postgres-durable concrete :class:`ConnectorTokenStore`.

Postgres (table ``connector_connections``, defined in the skeleton init SQL) is the durable
source of truth: a connection's facts one column each, its secrets the sealed blob beside them,
which the store treats as opaque bytes. ``get`` alone reads through the cache
(:mod:`tai42_skeleton.connectors.store.connection_cache`) and fills it on a miss; every other
read is one Postgres read. A write commits to Postgres and then moves the cache.

A row whose ``session_expires_at`` has passed is served by no read but those that say so.

Three partial unique indexes are the authority a claim meets, whichever write makes it: two for
the slots of a ``one`` connector, whose violation raises :class:`ConnectionSlotTakenError`, and
one for the accounts of a ``many`` connector, whose violation raises
:class:`ConnectionAccountTakenError`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal

from psycopg import Rollback, sql
from psycopg.errors import UniqueViolation
from psycopg.types.json import Json
from tai42_contract.connectors.errors import ConnectorError, MalformedConnectionIdError
from tai42_contract.connectors.models import CONNECTION_KIND, ConnectionFacts, normalize_uuid
from tai42_contract.connectors.store import (
    ConnectionAccountTakenError,
    ConnectionSlot,
    ConnectionSlotTakenError,
    ConnectorTokenStore,
    SlotHolder,
    StoredConnection,
    slot_of,
)
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient, read_connection
from tai42_kit.db import component_store_settings

from tai42_skeleton.connectors.settings import connector_store_settings
from tai42_skeleton.connectors.store.connection_cache import ConnectionCache
from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.ownership.record_lock import lock_owned_records

_SLOT_INDEXES = frozenset({"connector_connections_private_slot", "connector_connections_shared_slot"})
_ACCOUNT_INDEX = "connector_connections_account"

# The facts with a column of their own beside the key. ``enabled`` has none: a connection's is always true.
_KEPT = tuple(name for name in ConnectionFacts.model_fields if name not in ("connection_id", "enabled"))
_FACTS = ("connection_id", *_KEPT)
_WRITTEN = (*_KEPT, "encrypted_blob", "session_expires_at")
_COLUMNS = ("connection_id", *_WRITTEN)


def _columns(table: str) -> sql.Composed:
    return sql.SQL(", ").join(sql.Identifier(table, name) for name in _COLUMNS)


_ROW = _columns("connector_connections")
_LIVE = sql.SQL("(session_expires_at IS NULL OR session_expires_at > now())")
_LAPSED = sql.SQL("session_expires_at <= now()")
# The account index's filter, for one connector and account.
_ACCOUNT_FILTER = sql.SQL("connector_id = %s AND account_identity = %s AND single IS NULL AND state <> 'revoked'")

# The clock carries a row's version past what a cache kept from another database holds of it.
_NEXT_VERSION = sql.SQL(
    "GREATEST(connector_connections.cache_version + 1, (extract(epoch FROM clock_timestamp()) * 1000000)::bigint)"
)

_INSERT = sql.SQL(
    "INSERT INTO connector_connections ({columns}) VALUES ({values}) ON CONFLICT (connection_id) "
).format(
    columns=sql.SQL(", ").join(map(sql.Identifier, _COLUMNS)),
    values=sql.SQL(", ").join([sql.Placeholder()] * len(_COLUMNS)),
)
_CREATE = sql.SQL("{insert}DO NOTHING RETURNING cache_version").format(insert=_INSERT)
_UPSERT = sql.SQL(
    "{insert}DO UPDATE SET {assignments}, cache_version = {next_version}, updated_at = now() RETURNING cache_version"
).format(
    insert=_INSERT,
    assignments=sql.SQL(", ").join(
        sql.SQL("{column} = EXCLUDED.{column}").format(column=sql.Identifier(name)) for name in _WRITTEN
    ),
    next_version=_NEXT_VERSION,
)
_REPLACE = sql.SQL(
    "UPDATE connector_connections SET {assignments}, cache_version = {next_version}, updated_at = now() "
    "WHERE connection_id = %s AND encrypted_blob = %s RETURNING cache_version"
).format(
    assignments=sql.SQL(", ").join(sql.SQL("{column} = %s").format(column=sql.Identifier(name)) for name in _WRITTEN),
    next_version=_NEXT_VERSION,
)
_DELETE_LAPSED_ACCOUNT_HOLDER = sql.SQL(
    "DELETE FROM connector_connections WHERE {account_filter} "
    "AND connection_id <> %s AND {lapsed} RETURNING connection_id, cache_version"
).format(account_filter=_ACCOUNT_FILTER, lapsed=_LAPSED)
# ``ended`` is each row as it stood, locked in one order so two endings never deadlock.
_END = sql.SQL(
    "WITH ended AS (SELECT * FROM connector_connections WHERE connector_id = %s AND state <> 'revoked' "
    "ORDER BY connection_id FOR UPDATE) "
    "UPDATE connector_connections SET state = 'revoked', state_text = %s, vendor_revocation = NULL, "
    "single = CASE WHEN ended.single IS NULL THEN NULL ELSE false END, access_token_expires_at = NULL, "
    "encrypted_blob = ''::bytea, session_expires_at = %s, cache_version = {next_version}, updated_at = now() "
    "FROM ended WHERE connector_connections.connection_id = ended.connection_id "
    "RETURNING {row}, connector_connections.cache_version"
).format(next_version=_NEXT_VERSION, row=_columns("ended"))


@dataclass(frozen=True)
class RestoreRowResult:
    """What :meth:`RedisPgConnectorTokenStore.restore` did with one row, keyed by its canonical id.

    ``refusal`` is the text of the ``refused`` row's held slot or account.
    """

    connection_id: str
    outcome: Literal["created", "updated", "skipped_existing", "refused"]
    refusal: str | None = None


@dataclass(frozen=True)
class EndedConnection:
    """One connection an ending wrote ``revoked``: as it stood before, and the row's version since."""

    was: StoredConnection
    version: int


@dataclass(frozen=True)
class _Written:
    """One durable write: the row's version, and the lapsed holder of its account it deleted, with its version."""

    version: int
    deleted: tuple[str, int] | None


def _canonical_id(connection_id: str) -> str:
    try:
        return normalize_uuid(connection_id)
    except (ValueError, TypeError) as exc:
        raise MalformedConnectionIdError(f"connection_id is not a valid UUID: {connection_id!r}") from exc


def _values(connection: StoredConnection) -> list[Any]:
    """The column values of ``connection``, in ``_COLUMNS`` order."""
    facts = connection.facts
    values: list[Any] = [getattr(facts, name) for name in _FACTS]
    values[_FACTS.index("details")] = Json(facts.details)
    values[_FACTS.index("settings")] = Json(facts.settings)
    values[_FACTS.index("grant")] = None if facts.grant is None else Json(facts.grant.model_dump())
    return [*values, connection.blob, connection.session_expires_at]


def _connection(row: Sequence[Any]) -> StoredConnection:
    """The connection of the leading ``_COLUMNS`` of ``row``."""
    facts = dict(zip(_FACTS, row, strict=False))
    facts["connection_id"] = str(facts["connection_id"])
    blob, session_expires_at = row[len(_FACTS) : len(_COLUMNS)]
    return StoredConnection(
        facts=ConnectionFacts.model_validate(facts), blob=bytes(blob), session_expires_at=session_expires_at
    )


def _refusal(exc: UniqueViolation, facts: ConnectionFacts) -> ConnectorError | None:
    """The refusal a unique violation of a claim's index means; ``None`` for any other violation."""
    index = exc.diag.constraint_name
    if index in _SLOT_INDEXES:
        return ConnectionSlotTakenError(slot_of(facts))
    if index == _ACCOUNT_INDEX:
        if facts.account_identity is None:
            raise AssertionError("the account index holds no row without an account")
        return ConnectionAccountTakenError(facts.account_identity)
    return None


async def _write(
    cur: Any, connection: StoredConnection, statement: sql.Composed, params: Sequence[Any]
) -> _Written | None:
    """Run the write of ``connection``, its account's lapsed holder deleted first; ``None`` where it wrote no row.

    The caller's transaction, or savepoint, undoes the delete with a write that did not happen.
    """
    facts = connection.facts
    deleted = None
    if facts.single is None and facts.state != "revoked" and facts.account_identity is not None:
        await cur.execute(
            _DELETE_LAPSED_ACCOUNT_HOLDER, (facts.connector_id, facts.account_identity, facts.connection_id)
        )
        holder = await cur.fetchone()
        deleted = None if holder is None else (str(holder[0]), int(holder[1]))
    try:
        await cur.execute(statement, params)
    except UniqueViolation as exc:
        refusal = _refusal(exc, facts)
        if refusal is None:
            raise
        raise refusal from exc
    row = await cur.fetchone()
    return None if row is None else _Written(version=int(row[0]), deleted=deleted)


def _pool() -> Any:
    return client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT))


async def _read(statement: sql.Composed, params: Sequence[Any] = ()) -> list[tuple]:
    async with _pool() as pool, read_connection(pool) as conn, conn.cursor() as cur:
        await cur.execute(statement, params)
        return await cur.fetchall()


class RedisPgConnectorTokenStore(ConnectorTokenStore):
    """Redis-cached, Postgres-durable token store."""

    def __init__(self) -> None:
        """Put the connector store's cache in front of the skeleton's database."""
        self._cache = ConnectionCache(connector_store_settings())

    # -- ConnectorTokenStore API ---------------------------------------------

    async def get(
        self, connection_id: str, *, include_expired: bool = False, durable: bool = False
    ) -> StoredConnection | None:
        """The connection, from the cache first and from Postgres on a miss, or always from Postgres (``durable``)."""
        connection_id = _canonical_id(connection_id)
        if not durable:
            cached = await self._cache.read(connection_id)
            if cached is not None:
                return cached
        live = sql.SQL("") if include_expired else sql.SQL(" AND {live}").format(live=_LIVE)
        rows = await _read(
            sql.SQL("SELECT {row}, cache_version FROM connector_connections WHERE connection_id = %s{live}").format(
                row=_ROW, live=live
            ),
            (connection_id,),
        )
        if not rows:
            return None
        connection = _connection(rows[0])
        await self._cache.install_committed(connection, int(rows[0][-1]))
        return connection

    async def put(
        self, connection: StoredConnection, *, create_only: bool = False, expected_blob: bytes | None = None
    ) -> bool:
        """Write the connection durably, then move its cache entry; whether the write committed.

        A lost compare-and-set drops the cache entry still serving ``expected_blob``, so the
        caller's next read is the peer's record.
        """
        if create_only and expected_blob is not None:
            raise ValueError("put: create_only and expected_blob are mutually exclusive")
        connection_id = connection.facts.connection_id
        params = _values(connection)
        if expected_blob is not None:
            statement, params = _REPLACE, [*params[1:], connection_id, expected_blob]
        else:
            statement = _CREATE if create_only else _UPSERT

        written = None
        async with _pool() as pool, pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            written = await _write(cur, connection, statement, params)
            if written is None:
                raise Rollback
        if written is not None:
            await self._move_cache(connection, written)
            return True
        if expected_blob is None:
            raise ConnectorError(f"create-only put: record already exists for {connection_id}")
        await self._cache.drop_served(connection_id, expected_blob)
        return False

    async def delete(self, connection_id: str) -> None:
        """Delete the connection's row, then put a tombstone over its cache entry."""
        connection_id = _canonical_id(connection_id)
        async with _pool() as pool, pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM connector_connections WHERE connection_id = %s RETURNING cache_version", (connection_id,)
            )
            row = await cur.fetchone()
        if row is None:
            await self._cache.drop(connection_id)
        else:
            await self._cache.tombstone_committed(connection_id, int(row[0]))

    async def delete_lapsed_slot_holder(self, slot: ConnectionSlot, *, claimant: str) -> StoredConnection | None:
        """Delete the lapsed connection holding ``slot`` unless it is ``claimant``, and return it as it stood."""
        held, params = _slot_filter(slot)
        async with _pool() as pool, pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                sql.SQL(
                    "DELETE FROM connector_connections WHERE {held} AND connection_id <> %s AND {lapsed} "
                    "RETURNING {row}, cache_version"
                ).format(held=held, lapsed=_LAPSED, row=_ROW),
                (*params, _canonical_id(claimant)),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        deleted = _connection(row)
        await self._cache.tombstone_committed(deleted.facts.connection_id, int(row[-1]))
        return deleted

    async def live_connections(self, connector_id: str | None = None) -> list[StoredConnection]:
        """Every live connection, of ``connector_id`` alone where given, in ``connection_id`` order."""
        of_connector = sql.SQL("" if connector_id is None else " AND connector_id = %s")
        rows = await _read(
            sql.SQL("SELECT {row} FROM connector_connections WHERE {live}{of_connector} ORDER BY connection_id").format(
                row=_ROW, live=_LIVE, of_connector=of_connector
            ),
            () if connector_id is None else (connector_id,),
        )
        return [_connection(row) for row in rows]

    async def usable_connections(self, connector_id: str, principal: str) -> list[StoredConnection]:
        """The principal's own private and every shared live connection of ``connector_id``."""
        rows = await _read(
            sql.SQL(
                "SELECT {row} FROM connector_connections "
                "WHERE connector_id = %s AND (visibility = 'shared' OR owner = %s) AND {live} ORDER BY connection_id"
            ).format(row=_ROW, live=_LIVE),
            (connector_id, principal),
        )
        return [_connection(row) for row in rows]

    async def account_connection(self, connector_id: str, account_identity: str) -> StoredConnection | None:
        """The live connection holding ``account_identity`` on ``connector_id``, read over the account index."""
        rows = await _read(
            sql.SQL("SELECT {row} FROM connector_connections WHERE {account_filter} AND {live}").format(
                row=_ROW, account_filter=_ACCOUNT_FILTER, live=_LIVE
            ),
            (connector_id, account_identity),
        )
        return _connection(rows[0]) if rows else None

    async def slot_holder(self, slot: ConnectionSlot) -> SlotHolder | None:
        """The connection holding ``slot``, lapsed or live, read over the slot's index."""
        held, params = _slot_filter(slot)
        rows = await _read(
            sql.SQL("SELECT connection_id, {lapsed} FROM connector_connections WHERE {held}").format(
                lapsed=_LAPSED, held=held
            ),
            params,
        )
        return SlotHolder(connection_id=str(rows[0][0]), lapsed=bool(rows[0][1])) if rows else None

    # -- the store's own -----------------------------------------------------

    async def standing_counts(self, connector_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        """How many live connections of each of ``connector_ids``, none ``revoked``, each owner holds.

        A connector nobody holds one of is absent.
        """
        rows = await _read(
            sql.SQL(
                "SELECT connector_id, owner, count(*) FROM connector_connections "
                "WHERE connector_id = ANY(%s) AND state <> 'revoked' AND {live} GROUP BY connector_id, owner"
            ).format(live=_LIVE),
            (list(connector_ids),),
        )
        counts: dict[str, dict[str, int]] = {}
        for connector_id, owner, held in rows:
            counts.setdefault(connector_id, {})[owner] = held
        return counts

    async def list_all_including_expired(self) -> list[StoredConnection]:
        """Every connection, lapsed ones included, in ``connection_id`` order."""
        rows = await _read(sql.SQL("SELECT {row} FROM connector_connections ORDER BY connection_id").format(row=_ROW))
        return [_connection(row) for row in rows]

    async def rewrite_blob(self, connection: StoredConnection, blob: bytes) -> bool:
        """Compare-and-set the sealed blob of ``connection`` alone, as it was read; whether it committed.

        No write changes a fact and leaves a held secret's blob as it was; the session's end moves without it.
        """
        connection_id = connection.facts.connection_id
        async with _pool() as pool, pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                sql.SQL(
                    "UPDATE connector_connections SET encrypted_blob = %s, cache_version = {next_version}, "
                    "updated_at = now() WHERE connection_id = %s AND encrypted_blob = %s "
                    "RETURNING session_expires_at, cache_version"
                ).format(next_version=_NEXT_VERSION),
                (blob, connection_id, connection.blob),
            )
            row = await cur.fetchone()
        if row is None:
            return False
        session_expires_at, version = row
        rewritten = replace(connection, blob=blob, session_expires_at=session_expires_at)
        await self._cache.install_committed(rewritten, int(version))
        return True

    async def end_connections(
        self, connector_id: str, *, state_text: str, session_expires_at: datetime
    ) -> list[EndedConnection]:
        """:meth:`end_connections_on` on a connection of its own, committed and out of the cache."""
        async with _pool() as pool, pool.connection() as conn, conn.transaction():
            ended = await self.end_connections_on(
                conn, connector_id, state_text=state_text, session_expires_at=session_expires_at
            )
        await self.uncache_ended(ended)
        return ended

    async def end_connections_on(
        self, conn: Any, connector_id: str, *, state_text: str, session_expires_at: datetime
    ) -> list[EndedConnection]:
        """Write every connection of ``connector_id`` not ``revoked`` ``revoked`` with ``state_text``, in one statement.

        Lapsed ones too; each is emptied of its secrets, holds no slot and has no vendor's answer yet.
        Runs on ``conn``'s transaction: once it has committed, the caller hands the answer to
        :meth:`uncache_ended`.
        """
        async with conn.cursor() as cur:
            await cur.execute(_END, (connector_id, state_text, session_expires_at))
            rows = await cur.fetchall()
        ended = [EndedConnection(was=_connection(row), version=int(row[-1])) for row in rows]
        return sorted(ended, key=lambda one: one.was.facts.connection_id)

    async def uncache_ended(self, ended: Sequence[EndedConnection]) -> None:
        """Put a tombstone over each ended connection's cache entry, so it is read from Postgres."""
        for one in ended:
            await self._cache.tombstone_committed(one.was.facts.connection_id, one.version)

    async def restore(self, connections: Sequence[StoredConnection], *, overwrite: bool) -> list[RestoreRowResult]:
        """Write each connection durably, then move its cache entry to the new version.

        One transaction holding the owned-record lock of every connection it is given, taken before
        it reads which exist: an act on one of them waits, and then decides on what was restored.
        Each row is written in its own savepoint, so a held slot or account is that row's
        ``refused`` outcome while the rest restore, and any other database error aborts the
        restore. An existing row under ``overwrite=False`` is ``skipped_existing``: neither it nor
        its cache entry is touched. A Redis failure raises; the durable rows stand.
        """
        ids = [connection.facts.connection_id for connection in connections]
        results: list[RestoreRowResult] = []
        restored: list[tuple[StoredConnection, _Written]] = []
        async with _pool() as pool, pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await lock_owned_records(conn, CONNECTION_KIND.key, ids)
            await cur.execute(
                "SELECT connection_id FROM connector_connections WHERE connection_id = ANY(%s::uuid[])", (ids,)
            )
            existing = {str(row[0]) for row in await cur.fetchall()}
            for connection_id, connection in zip(ids, connections, strict=True):
                if connection_id in existing and not overwrite:
                    results.append(RestoreRowResult(connection_id, "skipped_existing"))
                    continue
                try:
                    async with conn.transaction():
                        written = await _write(cur, connection, _UPSERT, _values(connection))
                except (ConnectionSlotTakenError, ConnectionAccountTakenError) as exc:
                    results.append(RestoreRowResult(connection_id, "refused", str(exc)))
                    continue
                if written is None:
                    raise ConnectorError(f"the restore of connection {connection_id} wrote no row")
                results.append(RestoreRowResult(connection_id, "updated" if connection_id in existing else "created"))
                restored.append((connection, written))

        for connection, written in restored:
            await self._cache.install(connection, written.version)
            if written.deleted is not None:
                await self._cache.tombstone(*written.deleted)
        return results

    async def _move_cache(self, connection: StoredConnection, written: _Written) -> None:
        await self._cache.install_committed(connection, written.version)
        if written.deleted is not None:
            await self._cache.tombstone_committed(*written.deleted)


def _slot_filter(slot: ConnectionSlot) -> tuple[sql.SQL, tuple[str, ...]]:
    """The filter of the slot's own partial index, and its values."""
    if slot.visibility == "private":
        private = sql.SQL("single AND visibility = 'private' AND connector_id = %s AND owner = %s")
        return private, (slot.connector_id, slot.owner)
    return sql.SQL("single AND visibility = 'shared' AND connector_id = %s"), (slot.connector_id,)
