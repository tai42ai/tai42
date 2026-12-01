"""RedisPgConnectorTokenStore: round-trip, cache fallback, error degradation,
version-fenced cache coherence, and the slot arbitration of a ``one`` connector."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg.errors import UniqueViolation
from tai42_contract.connectors.errors import ConnectorError, MalformedConnectionIdError
from tai42_contract.connectors.store import ConnectionSlot, ConnectionSlotTakenError, LiveConnection, SlotHolder
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.impl.redis import RedisClient

import tai42_skeleton.connectors.store.redis_pg as redis_pg
from tai42_skeleton.connectors.store.redis_pg import (
    RedisPgConnectorTokenStore,
    RestoreRowResult,
    StoredConnection,
    _expireat_arg,
)

from .conftest import CID, CID2

_BLOB_FIELD = b"blob"
_VER_FIELD = b"ver"


def _expired(exp) -> bool:
    """A ``session_expires_at`` in the past, matching the durable read's now() filter."""
    return exp is not None and exp <= datetime.now(UTC)


def _slot_of(params: tuple) -> dict:
    return {"connector_id": params[1], "owner": params[2], "visibility": params[3], "single": params[4]}


def _slot_violation(slot: dict) -> UniqueViolation:
    """A UniqueViolation carrying the slot index name, as psycopg raises it when a slot index is tripped."""

    class _SlotViolation(UniqueViolation):
        diag: Any = SimpleNamespace(constraint_name=f"connector_connections_{slot['visibility']}_slot")

    return _SlotViolation()


# -- Stateful fakes ----------------------------------------------------------


class FakeRedis:
    def __init__(self, *, fail: set[str] | None = None) -> None:
        self.store: dict[str, dict[bytes, bytes]] = {}
        self.persisted: list[str] = []
        self.expired: list[tuple[str, int]] = []
        self.deleted: list[str] = []
        self._fail = fail or set()

    async def hget(self, key, field):
        if "hget" in self._fail:
            raise RuntimeError("redis down")
        return self.store.get(key, {}).get(field)

    async def delete(self, key):
        if "delete" in self._fail:
            raise RuntimeError("redis down")
        self.deleted.append(key)
        self.store.pop(key, None)

    async def eval(self, script, numkeys, *args):
        """Model the two version-fenced Lua scripts: the set-if-newer cache write
        (installs the blob + version only when absent or strictly newer) and the
        delete tombstone (replaces the record with a version-only marker, no blob,
        when absent or the deleted version is >= the cached one)."""
        if "eval" in self._fail:
            raise RuntimeError("redis down")
        if "DEL" in script:  # version-fenced delete tombstone
            key, ver_field, version, expireat = args
            curver = self.store.get(key, {}).get(ver_field)
            if curver is not None and int(curver) > int(version):
                return 0
            self.store[key] = {ver_field: str(int(version)).encode()}
            self.expired.append((key, int(expireat)))
            return 1
        key, ver_field, blob_field, blob, version, expireat = args
        curver = self.store.get(key, {}).get(ver_field)
        if curver is not None and int(curver) >= int(version):
            return 0
        rec = self.store.setdefault(key, {})
        rec[blob_field] = bytes(blob)
        rec[ver_field] = str(int(version)).encode()
        if expireat == "":
            self.persisted.append(key)
        else:
            self.expired.append((key, int(expireat)))
        return 1


class FakeCursor:
    def __init__(self, pg: FakePg) -> None:
        self._pg = pg
        self.rowcount = 0
        self._result_one = None
        self._result_all: list = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql, params=()):
        norm = " ".join(sql.split())
        self._pg.executed.append((norm, params))
        if norm.startswith("SELECT encrypted_blob"):
            cid = str(params[0])
            row = self._pg.rows.get(cid)
            # The default read excludes a session-expired row (WHERE ... AND
            # (session_expires_at IS NULL OR session_expires_at > now())); the
            # cleanup read (include_expired=True) drops that clause, so the SQL
            # carries the filter only on the serving path.
            filters_expired = "session_expires_at > now()" in norm
            if row is not None and filters_expired and _expired(row["exp"]):
                row = None
            self._result_one = None if row is None else (row["blob"], row["exp"], row["ver"])
        elif norm.startswith("SELECT connection_id, connector_id, owner, visibility, single, encrypted_blob"):
            # The full-row reads: every row (expired included), or one row by id.
            def full(c):
                r = self._pg.rows[c]
                return (uuid.UUID(c), r["connector_id"], r["owner"], r["visibility"], r["single"], r["blob"], r["exp"])

            if "WHERE connection_id = %s" in norm:
                cid = str(params[0])
                self._result_one = full(cid) if cid in self._pg.rows else None
            else:
                self._result_all = [full(c) for c in sorted(self._pg.rows)]
        elif norm.startswith("SELECT connection_id, owner, visibility, single, encrypted_blob FROM"):
            # The live-row reads, each filtering a lapsed session: one row by id; the connector's rows
            # the principal may use (own private, any shared); or every row.
            live = [
                (uuid.UUID(c), r["owner"], r["visibility"], r["single"], r["blob"])
                for c, r in sorted(self._pg.rows.items())
                if not _expired(r["exp"])
            ]
            if "WHERE connection_id = %s" in norm:
                wanted = params[0]
                self._result_one = next((row for row in live if row[0] == wanted), None)
            elif "WHERE connector_id = %s" in norm:
                connector_id, principal = params
                self._result_all = [
                    row
                    for row in live
                    if self._pg.rows[str(row[0])]["connector_id"] == connector_id
                    and (row[2] == "shared" or row[1] == principal)
                ]
            else:
                self._result_all = live
        elif norm.startswith("SELECT connection_id FROM connector_connections WHERE connection_id = ANY"):
            wanted = {str(u) for u in params[0]}
            self._result_all = [(uuid.UUID(c),) for c in self._pg.rows if c in wanted]
        elif norm.startswith("SELECT connection_id, session_expires_at <= now()"):
            # The holder of a single slot, lapsed or live (``NULL <= now()`` is null: no bound is live).
            connector_id, *owner = params
            held = [
                (uuid.UUID(c), None if r["exp"] is None else _expired(r["exp"]))
                for c, r in self._pg.rows.items()
                if r["connector_id"] == connector_id
                and r["single"]
                and r["visibility"] == ("private" if owner else "shared")
                and (not owner or r["owner"] == owner[0])
            ]
            self._result_one = held[0] if held else None
        elif norm.startswith("INSERT") and "DO NOTHING" in norm:
            # create_only: params = (cid, connector_id, owner, visibility, single, blob, exp)
            cid, blob, exp = str(params[0]), params[5], params[6]
            slot = _slot_of(params)
            if cid in self._pg.rows:
                self.rowcount = 0
                self._result_one = None  # connection_id conflict
            elif self._pg.slot_held(slot, cid):
                raise _slot_violation(slot)
            else:
                self._pg.rows[cid] = {"blob": blob, "exp": exp, "ver": 1, **slot}
                self.rowcount = 1
                self._result_one = (1,)
        elif norm.startswith("INSERT") and "DO UPDATE" in norm:
            # upsert: params = (cid, connector_id, owner, visibility, single, blob, exp); the DO UPDATE
            # writes the slot too, so a moved slot can trip an index against a DIFFERENT connection.
            cid, blob, exp = str(params[0]), params[5], params[6]
            slot = _slot_of(params)
            if self._pg.slot_held(slot, cid):
                raise _slot_violation(slot)
            existing = self._pg.rows.get(cid)
            if existing is None:
                self._pg.rows[cid] = {"blob": blob, "exp": exp, "ver": 1, **slot}
                ver = 1
            else:
                ver = existing["ver"] + 1
                existing.update(blob=blob, exp=exp, ver=ver, **slot)
            self.rowcount = 1
            self._result_one = (ver,)
        elif norm.startswith("UPDATE"):
            # CAS: params = (new_blob, exp, conn_uuid, expected_blob), or with the slot
            # (new_blob, exp, connector_id, owner, visibility, single, conn_uuid, expected_blob).
            moves_slot = len(params) == 8
            cid = str(params[6] if moves_slot else params[2])
            expected = params[7] if moves_slot else params[3]
            row = self._pg.rows.get(cid)
            if row is not None and row["blob"] == expected:
                if moves_slot:
                    slot = {
                        "connector_id": params[2],
                        "owner": params[3],
                        "visibility": params[4],
                        "single": params[5],
                    }
                    if self._pg.slot_held(slot, cid):
                        raise _slot_violation(slot)
                    row.update(slot)
                row.update(blob=params[0], exp=params[1], ver=row["ver"] + 1)
                self.rowcount = 1
                self._result_one = (row["ver"],)
            else:
                self.rowcount = 0
                self._result_one = None
        elif norm.startswith("DELETE"):
            cid = str(params[0])
            row = self._pg.rows.pop(cid, None)
            if row is None:
                self.rowcount = 0
                self._result_one = None
            else:
                self.rowcount = 1
                self._result_one = (row["ver"],)  # RETURNING cache_version

    async def fetchone(self):
        return self._result_one

    async def fetchall(self):
        return self._result_all


class FakeConn:
    def __init__(self, pg: FakePg) -> None:
        self._pg = pg

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    autocommit = False

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value

    def cursor(self):
        return FakeCursor(self._pg)

    def transaction(self):
        return FakeSavepoint(self._pg)


class FakeSavepoint:
    """A savepoint: on an exception the rows roll back to their state at entry, then it re-raises."""

    def __init__(self, pg: FakePg) -> None:
        self._pg = pg
        self._snapshot: dict[str, dict] = {}

    async def __aenter__(self):
        self._snapshot = {c: dict(r) for c, r in self._pg.rows.items()}
        return self

    async def __aexit__(self, exc_type, *exc):
        if exc_type is not None:
            self._pg.rows.clear()
            self._pg.rows.update(self._snapshot)
        return False


class FakePg:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.executed: list[tuple[str, tuple]] = []

    def slot_held(self, slot: dict, cid: str) -> bool:
        """Whether a ``single`` slot is held by another connection, as the two partial unique indexes say."""
        if not slot["single"]:
            return False
        for other, r in self.rows.items():
            if other == cid or not r["single"] or r["connector_id"] != slot["connector_id"]:
                continue
            if r["visibility"] != slot["visibility"]:
                continue
            if slot["visibility"] == "shared" or r["owner"] == slot["owner"]:
                return True
        return False

    def connection(self):
        return FakeConn(self)


SLOT = ConnectionSlot(connector_id="acme", owner="user:alice", visibility="private", single=True)


def _slot(owner: str, visibility: str = "private") -> ConnectionSlot:
    return ConnectionSlot(connector_id="acme", owner=owner, visibility=visibility, single=True)  # type: ignore[arg-type]


def _row(blob: bytes, exp=None, *, ver: int = 1, slot: ConnectionSlot = SLOT) -> dict:
    return {
        "blob": blob,
        "exp": exp,
        "ver": ver,
        "connector_id": slot.connector_id,
        "owner": slot.owner,
        "visibility": slot.visibility,
        "single": slot.single,
    }


@pytest.fixture
def store_fakes(monkeypatch):
    redis = FakeRedis()
    pg = FakePg()
    classes: list[type] = []

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        classes.append(client_cls)
        if client_cls is RedisClient:
            yield redis
        elif client_cls is PostgresClient:
            yield pg
        else:
            raise AssertionError(f"unexpected client {client_cls!r}")

    monkeypatch.setattr(redis_pg, "client_ctx", fake_client_ctx)
    return redis, pg, classes


# -- _expireat_arg -----------------------------------------------------------


def test_expireat_arg_none():
    assert _expireat_arg(None) is None


def test_expireat_arg_aware():
    dt = datetime(2030, 1, 1, tzinfo=UTC)
    assert _expireat_arg(dt) == int(dt.timestamp())


def test_expireat_arg_naive_treated_as_utc():
    naive = datetime(2030, 1, 1)
    assert _expireat_arg(naive) == int(naive.replace(tzinfo=UTC).timestamp())


# -- key helpers -------------------------------------------------------------


def test_rec_key_no_tenant_segment():
    store = RedisPgConnectorTokenStore()
    assert store._rec_key(CID) == f"connectors:rec:{CID}"


def test_as_uuid_invalid_raises():
    # A non-UUID connection_id can key no record: the store raises the typed
    # MalformedConnectionIdError the persistence boundary maps to a 404.
    with pytest.raises(MalformedConnectionIdError, match="not a valid UUID"):
        RedisPgConnectorTokenStore._as_uuid("not-a-uuid")


# -- put / get / delete / list ----------------------------------------------


async def test_put_then_get_cache_hit(store_fakes):
    _redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    await store.put(CID, b"cipher", slot=SLOT)
    # served from the redis cache (no SELECT executed)
    assert await store.get(CID) == b"cipher"
    assert not any(s.startswith("SELECT encrypted_blob") for s, _ in pg.executed)


async def test_put_requires_the_slot_for_insert(store_fakes):
    store = RedisPgConnectorTokenStore()
    with pytest.raises(ValueError, match="the slot is required for an insert"):
        await store.put(CID, b"x", create_only=True)


async def test_get_cache_miss_falls_back_to_pg_and_repopulates(store_fakes):
    redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    # Durable row exists, cache is cold.
    pg.rows[CID] = _row(b"durable", datetime(2030, 1, 1, tzinfo=UTC), ver=7)
    blob = await store.get(CID)
    assert blob == b"durable"
    # cache repopulated with the durable version
    assert redis.store[f"connectors:rec:{CID}"][_BLOB_FIELD] == b"durable"
    assert redis.store[f"connectors:rec:{CID}"][_VER_FIELD] == b"7"


async def test_get_pg_miss_returns_none(store_fakes):
    store = RedisPgConnectorTokenStore()
    assert await store.get(CID) is None


async def test_get_cache_error_degrades_to_pg(monkeypatch):
    redis = FakeRedis(fail={"hget"})
    pg = FakePg()
    pg.rows[CID] = _row(b"durable", None, ver=1)

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        yield redis if client_cls is RedisClient else pg

    monkeypatch.setattr(redis_pg, "client_ctx", fake_client_ctx)
    store = RedisPgConnectorTokenStore()
    assert await store.get(CID) == b"durable"


async def test_put_create_only_conflict_raises(store_fakes):
    store = RedisPgConnectorTokenStore()
    await store.put(CID, b"first", create_only=True, slot=SLOT)
    with pytest.raises(ConnectorError, match="already exists"):
        await store.put(CID, b"second", create_only=True, slot=SLOT)


async def test_put_create_only_held_slot_raises_slot_taken(store_fakes):
    """A second private connection of one owner of a ``one`` connector trips the private slot index,
    surfaced as ConnectionSlotTakenError — the store is the slot's authority."""
    store = RedisPgConnectorTokenStore()
    await store.put(CID, b"first", create_only=True, slot=SLOT)
    with pytest.raises(ConnectionSlotTakenError, match="already holds a private connection"):
        await store.put(CID2, b"second", create_only=True, slot=SLOT)


async def test_slot_holder_names_the_private_holder_lapsed_or_live(store_fakes):
    """A connection whose session lapsed is served by no read but still holds its slot: the read names
    it, marked lapsed; a live holder is named live; a free slot names none."""
    _redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    lapsed = datetime.now(UTC) - timedelta(hours=1)
    live = datetime.now(UTC) + timedelta(hours=1)
    await store.put(CID, b"lapsed", create_only=True, slot=SLOT, session_expires_at=lapsed)
    await store.put(CID2, b"other", create_only=True, slot=_slot("user:bob"), session_expires_at=live)
    assert await store.slot_holder(SLOT) == SlotHolder(connection_id=CID, lapsed=True)
    assert await store.slot_holder(_slot("user:bob")) == SlotHolder(connection_id=CID2, lapsed=False)
    assert await store.slot_holder(_slot("user:carol")) is None
    assert CID in pg.rows


async def test_slot_holder_names_the_shared_holder_whoever_owns_it(store_fakes):
    store = RedisPgConnectorTokenStore()
    await store.put(CID, b"shared", create_only=True, slot=_slot("user:bob", "shared"))
    assert await store.slot_holder(_slot("user:carol", "shared")) == SlotHolder(connection_id=CID, lapsed=False)
    assert await store.slot_holder(_slot("user:bob")) is None


async def test_a_record_written_with_no_slot_is_no_slots_holder(store_fakes):
    store = RedisPgConnectorTokenStore()
    beside = ConnectionSlot(connector_id="acme", owner="user:alice", visibility="private", single=False)
    await store.put(CID, b"beside", create_only=True, slot=beside)
    await store.put(CID2, b"own", create_only=True, slot=SLOT)
    assert await store.slot_holder(SLOT) == SlotHolder(connection_id=CID2, lapsed=False)


async def test_a_live_connection_keeps_its_slot(store_fakes):
    _redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    live = datetime.now(UTC) + timedelta(hours=1)
    await store.put(CID, b"live", create_only=True, slot=SLOT, session_expires_at=live)
    with pytest.raises(ConnectionSlotTakenError):
        await store.put(CID2, b"new", create_only=True, slot=SLOT)
    assert CID in pg.rows


async def test_put_upsert_overwrites(store_fakes):
    _redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    await store.put(CID, b"first", create_only=True, slot=SLOT)
    await store.put(CID, b"second", slot=SLOT)
    assert pg.rows[CID]["blob"] == b"second"


async def test_put_upsert_overwrites_the_slot(store_fakes):
    """A plain upsert with a changed slot writes the new slot columns (they back the slot
    indexes), not just the blob."""
    _redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    await store.put(CID, b"first", create_only=True, slot=SLOT)
    await store.put(
        CID, b"second", slot=ConnectionSlot(connector_id="beta", owner="user:bob", visibility="shared", single=False)
    )
    assert (pg.rows[CID]["connector_id"], pg.rows[CID]["owner"]) == ("beta", "user:bob")
    assert (pg.rows[CID]["visibility"], pg.rows[CID]["single"]) == ("shared", False)


async def test_put_upsert_into_a_held_slot_raises_slot_taken(store_fakes):
    """An upsert that moves a connection into a slot a DIFFERENT connection holds trips the slot
    index, surfaced as ConnectionSlotTakenError (the same translation the create-only path applies)."""
    store = RedisPgConnectorTokenStore()
    await store.put(CID, b"a", create_only=True, slot=SLOT)
    await store.put(CID2, b"b", create_only=True, slot=_slot("user:bob"))
    with pytest.raises(ConnectionSlotTakenError, match="already holds a private connection"):
        await store.put(CID2, b"b2", slot=SLOT)


async def test_put_cas_match_commits_and_returns_true(store_fakes):
    _redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    pg.rows[CID] = _row(b"old", None, ver=3)
    committed = await store.put(CID, b"new", expected_blob=b"old")
    assert committed is True
    assert pg.rows[CID]["blob"] == b"new"
    assert pg.rows[CID]["ver"] == 4  # version bumped


async def test_put_cas_executes_versioned_conditional_update(store_fakes):
    """The durable CAS is a single UPDATE gated on the exact blob, bumping the
    version, with params in (blob, expiry, connection_id, expected_blob) order."""
    _redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    pg.rows[CID] = _row(b"old", None, ver=1)
    await store.put(CID, b"new", expected_blob=b"old")
    update_sql, params = next((s, p) for s, p in pg.executed if s.startswith("UPDATE"))
    assert "WHERE connection_id = %s AND encrypted_blob = %s" in update_sql
    assert "cache_version = cache_version + 1" in update_sql
    assert "RETURNING cache_version" in update_sql
    assert params == (b"new", None, RedisPgConnectorTokenStore._as_uuid(CID), b"old")


async def test_put_cas_mismatch_returns_false_and_leaves_row(store_fakes):
    _redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    pg.rows[CID] = _row(b"current", None, ver=2)  # a peer already rotated it
    committed = await store.put(CID, b"loser", expected_blob=b"stale")
    assert committed is False
    assert pg.rows[CID]["blob"] == b"current"  # durable record NOT clobbered
    assert pg.rows[CID]["ver"] == 2  # version untouched


async def test_put_cas_missing_row_returns_false(store_fakes):
    store = RedisPgConnectorTokenStore()
    assert await store.put(CID, b"x", expected_blob=b"whatever") is False


async def test_put_cas_and_create_only_mutually_exclusive(store_fakes):
    store = RedisPgConnectorTokenStore()
    with pytest.raises(ValueError, match="mutually exclusive"):
        await store.put(CID, b"x", create_only=True, expected_blob=b"y")


async def test_put_cas_refreshes_cache_when_version_newer(store_fakes):
    redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    pg.rows[CID] = _row(b"old", None, ver=1)
    redis.store[f"connectors:rec:{CID}"] = {_BLOB_FIELD: b"old", _VER_FIELD: b"1"}
    await store.put(CID, b"new", expected_blob=b"old")  # durable bumps to ver 2
    # cache set-if-newer advanced the field to the committed value
    assert redis.store[f"connectors:rec:{CID}"][_BLOB_FIELD] == b"new"
    assert redis.store[f"connectors:rec:{CID}"][_VER_FIELD] == b"2"


async def test_put_rejects_non_bytes(store_fakes):
    store = RedisPgConnectorTokenStore()
    with pytest.raises(TypeError, match="blob must be bytes"):
        await store.put(CID, "not-bytes", slot=SLOT)  # type: ignore[arg-type]


async def test_put_with_session_expiry_sets_expireat(store_fakes):
    redis, _pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    exp = datetime(2030, 6, 1, tzinfo=UTC)
    await store.put(CID, b"x", session_expires_at=exp, slot=SLOT)
    assert redis.expired[-1] == (f"connectors:rec:{CID}", int(exp.timestamp()))


async def test_put_without_expiry_persists_key(store_fakes):
    redis, _pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    await store.put(CID, b"x", slot=SLOT)
    assert f"connectors:rec:{CID}" in redis.persisted


# -- cache coherence (version fence) -----------------------------------------


async def test_stale_read_populate_cannot_poison_a_newer_cache(store_fakes):
    """The poisoning interleaving: a reader loads durable V1, a concurrent CAS
    writer commits V2 and refreshes the cache to V2, THEN the reader's late
    read-populate runs holding its stale V1 snapshot. The version fence makes the
    late populate a no-op, so the cache never regresses below the latest durable
    write (no expired token served past a completed refresh)."""
    redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()

    # Durable V1 the reader snapshots on its cache-miss SELECT.
    pg.rows[CID] = _row(b"V1", None, ver=1)
    v1_blob, v1_exp, v1_ver = b"V1", None, 1

    # A concurrent CAS writer commits V2 and refreshes the cache to V2.
    committed = await store.put(CID, b"V2", expected_blob=b"V1")
    assert committed is True
    assert redis.store[f"connectors:rec:{CID}"][_BLOB_FIELD] == b"V2"

    # The reader's LATE read-populate now runs with its stale V1 snapshot.
    await store._cache_set(CID, v1_blob, v1_exp, v1_ver)

    # The version fence rejected the stale write — cache still holds V2.
    assert redis.store[f"connectors:rec:{CID}"][_BLOB_FIELD] == b"V2"
    assert redis.store[f"connectors:rec:{CID}"][_VER_FIELD] == b"2"


async def test_cache_write_failure_invalidates_stale_entry(monkeypatch):
    """A cache-write failure after a durable commit must not leave a stale entry:
    the store deletes the key so the next read repopulates from Postgres."""
    redis = FakeRedis(fail={"eval"})
    redis.store[f"connectors:rec:{CID}"] = {_BLOB_FIELD: b"stale", _VER_FIELD: b"1"}
    pg = FakePg()

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        yield redis if client_cls is RedisClient else pg

    monkeypatch.setattr(redis_pg, "client_ctx", fake_client_ctx)
    store = RedisPgConnectorTokenStore()
    await store.put(CID, b"durable", slot=SLOT)  # eval fails
    assert pg.rows[CID]["blob"] == b"durable"  # durable commit stands
    # stale cache entry invalidated so the next read repopulates from Postgres
    assert f"connectors:rec:{CID}" not in redis.store
    assert f"connectors:rec:{CID}" in redis.deleted


async def test_cache_write_and_invalidate_both_fail_is_loud(monkeypatch, caplog):
    """If the post-failure invalidation also fails, it is logged LOUDLY (ERROR),
    never silently — the record may serve stale until its TTL."""
    import logging

    redis = FakeRedis(fail={"eval", "delete"})
    pg = FakePg()

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        yield redis if client_cls is RedisClient else pg

    monkeypatch.setattr(redis_pg, "client_ctx", fake_client_ctx)
    store = RedisPgConnectorTokenStore()
    with caplog.at_level(logging.ERROR):
        await store.put(CID, b"durable", slot=SLOT)  # no raise
    assert pg.rows[CID]["blob"] == b"durable"
    assert any(rec.levelno == logging.ERROR for rec in caplog.records)


async def test_cache_write_failure_does_not_mask_commit(monkeypatch):
    redis = FakeRedis(fail={"eval"})
    pg = FakePg()

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        yield redis if client_cls is RedisClient else pg

    monkeypatch.setattr(redis_pg, "client_ctx", fake_client_ctx)
    store = RedisPgConnectorTokenStore()
    await store.put(CID, b"durable", slot=SLOT)  # no raise
    assert pg.rows[CID]["blob"] == b"durable"


async def test_delete_drops_durable_and_cache(store_fakes):
    redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    await store.put(CID, b"x", slot=SLOT)
    await store.delete(CID)
    assert CID not in pg.rows
    # A tombstone (version-only marker, no blob) replaces the entry so a racing
    # read cannot resurrect it — the served blob is gone.
    assert _BLOB_FIELD not in redis.store.get(f"connectors:rec:{CID}", {})


async def test_delete_tombstone_blocks_stale_read_populate(store_fakes):
    """The resurrection interleaving: a reader loads durable V5 on its cache-miss
    SELECT, then a concurrent delete commits and writes the tombstone, THEN the
    reader's late read-populate runs holding its stale V5 snapshot. The tombstone
    fences the populate, so the deleted token never re-enters the cache."""
    redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    pg.rows[CID] = _row(b"live", None, ver=5)
    snap_blob, snap_exp, snap_ver = b"live", None, 5

    await store.delete(CID)
    assert CID not in pg.rows

    # The racing reader's LATE read-populate runs with its stale pre-delete snapshot.
    await store._cache_set(CID, snap_blob, snap_exp, snap_ver)

    key = f"connectors:rec:{CID}"
    assert _BLOB_FIELD not in redis.store.get(key, {})  # blocked — no blob resurrected
    assert await store.get(CID) is None  # miss → PG empty → None


async def test_delete_tombstone_overwrites_already_resurrected_blob(store_fakes):
    """The other ordering: the reader's read-populate lands FIRST (blob back in the
    cache at V5), then the delete's tombstone runs and must clear it."""
    redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    pg.rows[CID] = _row(b"live", None, ver=5)

    await store._cache_set(CID, b"live", None, 5)
    assert redis.store[f"connectors:rec:{CID}"][_BLOB_FIELD] == b"live"

    await store.delete(CID)

    key = f"connectors:rec:{CID}"
    assert _BLOB_FIELD not in redis.store.get(key, {})  # tombstone cleared the blob
    assert await store.get(CID) is None


async def test_delete_missing_row_drops_cache_key(store_fakes):
    """A delete that finds no durable row (already gone) has no version to fence,
    so it just drops any cache key best-effort."""
    redis, _pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    redis.store[f"connectors:rec:{CID}"] = {_BLOB_FIELD: b"stray", _VER_FIELD: b"1"}
    await store.delete(CID)
    assert f"connectors:rec:{CID}" in redis.deleted
    assert f"connectors:rec:{CID}" not in redis.store


async def test_delete_cache_error_does_not_mask_commit(monkeypatch):
    redis = FakeRedis(fail={"eval"})
    pg = FakePg()
    pg.rows[CID] = _row(b"x", None, ver=1)

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        yield redis if client_cls is RedisClient else pg

    monkeypatch.setattr(redis_pg, "client_ctx", fake_client_ctx)
    store = RedisPgConnectorTokenStore()
    await store.delete(CID)  # no raise
    assert CID not in pg.rows


async def test_delete_tombstone_and_invalidate_both_fail_is_loud(monkeypatch, caplog):
    """If the delete tombstone write AND its fallback key drop both fail, it is
    logged LOUDLY (ERROR) — a revoked token may linger in cache until its TTL."""
    import logging

    redis = FakeRedis(fail={"eval", "delete"})
    pg = FakePg()
    pg.rows[CID] = _row(b"x", None, ver=1)

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        yield redis if client_cls is RedisClient else pg

    monkeypatch.setattr(redis_pg, "client_ctx", fake_client_ctx)
    store = RedisPgConnectorTokenStore()
    with caplog.at_level(logging.ERROR):
        await store.delete(CID)  # no raise
    assert CID not in pg.rows  # durable delete stands
    assert any(rec.levelno == logging.ERROR for rec in caplog.records)


# -- session-expiry read enforcement (I) -------------------------------------


async def test_get_excludes_session_expired_row(store_fakes):
    """A cache-cold record whose session_expires_at is in the past is no longer
    served from Postgres — the durable read filters it out."""
    _redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    pg.rows[CID] = _row(b"dead", datetime(2000, 1, 1, tzinfo=UTC), ver=1)  # long expired
    assert await store.get(CID) is None


async def test_get_serves_unexpired_row(store_fakes):
    """A record whose session_expires_at is still in the future is served."""
    _redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    pg.rows[CID] = _row(b"live", datetime(2999, 1, 1, tzinfo=UTC), ver=1)
    assert await store.get(CID) == b"live"


async def test_get_include_expired_returns_expired_row_without_repopulating_cache(store_fakes):
    """The removal doors' read (include_expired=True) returns a session-expired row so
    it can still be removed — but it must NOT repopulate the hot cache, whose
    EXPIREAT would be in the past (an expired record may never be served)."""
    redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    pg.rows[CID] = _row(b"dead", datetime(2000, 1, 1, tzinfo=UTC), ver=1)  # long expired

    # Default serving read still hides it; cleanup read returns it.
    assert await store.get(CID) is None
    assert await store.get(CID, include_expired=True) == b"dead"
    # No cache entry was written for the expired record.
    assert f"connectors:rec:{CID}" not in redis.store


async def test_get_include_expired_serves_and_repopulates_a_live_row(store_fakes):
    """include_expired is a superset: a still-live row is returned AND repopulated
    into the cache exactly as the default read would."""
    redis, pg, _ = store_fakes
    store = RedisPgConnectorTokenStore()
    pg.rows[CID] = _row(b"live", datetime(2999, 1, 1, tzinfo=UTC), ver=4)
    assert await store.get(CID, include_expired=True) == b"live"
    assert redis.store[f"connectors:rec:{CID}"][_BLOB_FIELD] == b"live"
    assert redis.store[f"connectors:rec:{CID}"][_VER_FIELD] == b"4"


async def test_live_connections_reads_every_live_row_with_its_slot_once(store_fakes):
    """The list read: every row whose session has not lapsed, its slot's ``single`` beside its
    ciphertext, in ``connection_id`` order, in one Postgres read that never touches the cache."""
    redis, pg, _ = store_fakes
    beside = ConnectionSlot(connector_id="acme", owner="user:live", visibility="private", single=False)
    pg.rows[CID2] = _row(b"live", None, ver=1, slot=beside)
    pg.rows[CID] = _row(b"held", datetime(2999, 1, 1, tzinfo=UTC), ver=1, slot=_slot("user:held"))
    pg.rows["33333333-3333-4333-8333-333333333333"] = _row(
        b"dead", datetime(2000, 1, 1, tzinfo=UTC), ver=1, slot=_slot("user:dead")
    )
    executed_before = len(pg.executed)
    assert await RedisPgConnectorTokenStore().live_connections() == [
        LiveConnection(connection_id=CID, owner="user:held", visibility="private", single=True, blob=b"held"),
        LiveConnection(connection_id=CID2, owner="user:live", visibility="private", single=False, blob=b"live"),
    ]
    assert len(pg.executed) == executed_before + 1
    assert redis.store == {}


async def test_live_connections_empty(store_fakes):
    assert await RedisPgConnectorTokenStore().live_connections() == []


async def test_live_connection_reads_the_row_with_its_slot_once(store_fakes):
    """The record read: the one row with its slot's ``single``, a lapsed or missing one ``None``."""
    redis, pg, _ = store_fakes
    pg.rows[CID] = _row(b"held", None, ver=1, slot=_slot("user:held"))
    pg.rows[CID2] = _row(b"dead", datetime(2000, 1, 1, tzinfo=UTC), ver=1, slot=_slot("user:dead"))
    store = RedisPgConnectorTokenStore()
    executed_before = len(pg.executed)
    assert await store.live_connection(CID) == LiveConnection(
        connection_id=CID, owner="user:held", visibility="private", single=True, blob=b"held"
    )
    assert len(pg.executed) == executed_before + 1
    assert await store.live_connection(CID2) is None
    assert await store.live_connection("33333333-3333-4333-8333-333333333333") is None
    assert redis.store == {}


async def test_live_connection_refuses_a_malformed_id(store_fakes):
    with pytest.raises(MalformedConnectionIdError):
        await RedisPgConnectorTokenStore().live_connection("not-a-uuid")


def test_token_store_builds_concrete_store():
    """The engine's store accessor returns the concrete redis-pg store."""
    from tai42_skeleton.connectors.store import token_store

    assert isinstance(token_store(), RedisPgConnectorTokenStore)


# -- full listing, durable re-read, restore -----------------------------------


def _stored(
    cid: str,
    blob: bytes,
    exp: datetime | None = None,
    *,
    slot: ConnectionSlot = SLOT,
) -> StoredConnection:
    return StoredConnection(connection_id=cid, slot=slot, encrypted_blob=blob, session_expires_at=exp)


async def test_list_all_including_expired_returns_every_row_sorted(store_fakes):
    _redis, pg, _ = store_fakes
    past = datetime(2000, 1, 1, tzinfo=UTC)
    pg.rows[CID2] = _row(b"live", None, slot=_slot("user:b"))
    pg.rows[CID] = _row(b"lapsed", past, slot=_slot("user:a"))
    rows = await RedisPgConnectorTokenStore().list_all_including_expired()
    assert rows == [
        _stored(CID, b"lapsed", past, slot=_slot("user:a")),
        _stored(CID2, b"live", None, slot=_slot("user:b")),
    ]


async def test_reread_reads_durably_without_touching_the_cache(store_fakes):
    """A re-read returns the durable row (expired included) and never reads or writes Redis."""
    redis, pg, classes = store_fakes
    past = datetime(2000, 1, 1, tzinfo=UTC)
    pg.rows[CID] = _row(b"durable", past)
    redis.store[f"connectors:rec:{CID}"] = {_BLOB_FIELD: b"cached", _VER_FIELD: b"1"}
    row = await RedisPgConnectorTokenStore().reread(CID)
    assert row == _stored(CID, b"durable", past)
    assert classes == [PostgresClient]
    assert redis.store[f"connectors:rec:{CID}"] == {_BLOB_FIELD: b"cached", _VER_FIELD: b"1"}


async def test_reread_missing_row_is_none(store_fakes):
    assert await RedisPgConnectorTokenStore().reread(CID) is None


async def test_restore_creates_updates_and_skips_existing(store_fakes):
    _redis, pg, _ = store_fakes
    pg.rows[CID] = _row(b"old", None, ver=3)
    store = RedisPgConnectorTokenStore()
    cid3 = "33333333-3333-4333-8333-333333333333"

    skipped = await store.restore([_stored(CID, b"new")], overwrite=False)
    assert skipped == [RestoreRowResult(connection_id=CID, outcome="skipped_existing")]
    assert pg.rows[CID]["blob"] == b"old"

    results = await store.restore(
        [_stored(CID, b"new"), _stored(cid3, b"third", slot=_slot("user:third"))],
        overwrite=True,
    )
    assert results == [
        RestoreRowResult(connection_id=CID, outcome="updated"),
        RestoreRowResult(connection_id=cid3, outcome="created"),
    ]
    assert pg.rows[CID]["blob"] == b"new"
    assert pg.rows[CID]["ver"] == 4
    assert pg.rows[cid3]["blob"] == b"third"


async def test_restore_reports_a_held_slot_per_row_and_restores_the_rest(store_fakes):
    _redis, pg, _ = store_fakes
    pg.rows[CID] = _row(b"holder", None, slot=SLOT)
    cid3 = "33333333-3333-4333-8333-333333333333"
    results = await RedisPgConnectorTokenStore().restore(
        [_stored(CID2, b"clash", slot=SLOT), _stored(cid3, b"clean", slot=_slot("user:home"))],
        overwrite=False,
    )
    assert results == [
        RestoreRowResult(connection_id=CID2, outcome="slot_taken"),
        RestoreRowResult(connection_id=cid3, outcome="created"),
    ]
    assert CID2 not in pg.rows
    assert pg.rows[cid3]["blob"] == b"clean"


async def test_restore_keys_rows_on_the_canonical_id(store_fakes):
    """A non-canonical id (upper case) is stored, reported and cached under its canonical form."""
    redis, pg, _ = store_fakes
    pg.rows[CID] = _row(b"old", None, ver=1)
    results = await RedisPgConnectorTokenStore().restore([_stored(CID.upper(), b"new")], overwrite=False)
    assert results == [RestoreRowResult(connection_id=CID, outcome="skipped_existing")]
    results = await RedisPgConnectorTokenStore().restore([_stored(CID.upper(), b"new")], overwrite=True)
    assert results == [RestoreRowResult(connection_id=CID, outcome="updated")]
    assert redis.store[f"connectors:rec:{CID}"][_BLOB_FIELD] == b"new"


async def test_restore_writes_back_the_cache_at_the_new_version(store_fakes):
    """A warm entry at the old version is replaced by the restored blob at the restored row's version."""
    redis, pg, _ = store_fakes
    pg.rows[CID] = _row(b"old", None, ver=1)
    redis.store[f"connectors:rec:{CID}"] = {_BLOB_FIELD: b"old", _VER_FIELD: b"1"}
    await RedisPgConnectorTokenStore().restore([_stored(CID, b"restored")], overwrite=True)
    assert redis.store[f"connectors:rec:{CID}"] == {_BLOB_FIELD: b"restored", _VER_FIELD: b"2"}


async def test_restore_skip_leaves_the_warm_cache_untouched(store_fakes):
    redis, pg, _ = store_fakes
    pg.rows[CID] = _row(b"old", None, ver=1)
    redis.store[f"connectors:rec:{CID}"] = {_BLOB_FIELD: b"old", _VER_FIELD: b"1"}
    await RedisPgConnectorTokenStore().restore([_stored(CID, b"restored")], overwrite=False)
    assert redis.store[f"connectors:rec:{CID}"] == {_BLOB_FIELD: b"old", _VER_FIELD: b"1"}
    assert redis.deleted == []


async def test_restore_tombstones_an_expired_row_at_the_new_version(store_fakes):
    """An expired restored row leaves a version-only tombstone at its new version, never a blob."""
    redis, pg, _ = store_fakes
    pg.rows[CID] = _row(b"old", None, ver=1)
    redis.store[f"connectors:rec:{CID}"] = {_BLOB_FIELD: b"old", _VER_FIELD: b"1"}
    past = datetime(2000, 1, 1, tzinfo=UTC)
    await RedisPgConnectorTokenStore().restore([_stored(CID, b"lapsed", past)], overwrite=True)
    assert redis.store[f"connectors:rec:{CID}"] == {_VER_FIELD: b"2"}
    assert pg.rows[CID]["blob"] == b"lapsed"


async def test_restore_cache_write_back_failure_raises_after_the_commit(monkeypatch):
    redis = FakeRedis(fail={"eval"})
    pg = FakePg()

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        yield redis if client_cls is RedisClient else pg

    monkeypatch.setattr(redis_pg, "client_ctx", fake_client_ctx)
    with pytest.raises(RuntimeError, match="redis down"):
        await RedisPgConnectorTokenStore().restore([_stored(CID, b"restored")], overwrite=True)
    assert pg.rows[CID]["blob"] == b"restored"


async def test_restore_expired_row_tombstone_failure_raises(monkeypatch):
    redis = FakeRedis(fail={"eval"})
    pg = FakePg()

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        yield redis if client_cls is RedisClient else pg

    monkeypatch.setattr(redis_pg, "client_ctx", fake_client_ctx)
    past = datetime(2000, 1, 1, tzinfo=UTC)
    with pytest.raises(RuntimeError, match="redis down"):
        await RedisPgConnectorTokenStore().restore([_stored(CID, b"lapsed", past)], overwrite=True)


async def test_restore_reraises_a_non_slot_unique_violation(monkeypatch, store_fakes):

    class _PkViolation(UniqueViolation):
        diag: Any = SimpleNamespace(constraint_name="connector_connections_pkey")

    original = FakeCursor.execute

    async def failing_execute(self, sql, params=()):
        if sql.lstrip().startswith("INSERT"):
            raise _PkViolation()
        return await original(self, sql, params)

    monkeypatch.setattr(FakeCursor, "execute", failing_execute)
    with pytest.raises(UniqueViolation):
        await RedisPgConnectorTokenStore().restore([_stored(CID, b"x")], overwrite=True)


async def test_usable_connections_reads_the_principals_own_and_the_shared_live_rows_once(store_fakes):
    redis, pg, _ = store_fakes
    shared = ConnectionSlot(connector_id="acme", owner="user:bob", visibility="shared", single=True)
    pg.rows[CID] = _row(b"a", None, slot=SLOT)
    pg.rows[CID2] = _row(b"b", None, slot=shared)
    pg.rows["33333333-3333-4333-8333-333333333333"] = _row(b"c", datetime(2000, 1, 1, tzinfo=UTC), slot=_slot("user:c"))
    pg.rows["44444444-4444-4444-8444-444444444444"] = _row(
        b"d", None, slot=ConnectionSlot(connector_id="beta", owner="user:alice", visibility="private", single=False)
    )
    pg.rows["55555555-5555-4555-8555-555555555555"] = _row(b"e", None, slot=_slot("user:bob"))
    executed_before = len(pg.executed)
    assert await RedisPgConnectorTokenStore().usable_connections("acme", "user:alice") == [
        LiveConnection(connection_id=CID, owner="user:alice", visibility="private", single=True, blob=b"a"),
        LiveConnection(connection_id=CID2, owner="user:bob", visibility="shared", single=True, blob=b"b"),
    ]
    assert len(pg.executed) == executed_before + 1
    assert redis.store == {}
