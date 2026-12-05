"""A stateful in-memory model of the ``connector_connections`` table the connection store's Postgres half runs
against: its rows, the two partial unique slot indexes, and savepoint rollback."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from psycopg.errors import UniqueViolation
from tai42_contract.connectors.store import ConnectionSlot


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


def connection_row(blob: bytes, exp=None, *, ver: int = 1, slot: ConnectionSlot = SLOT) -> dict:
    return {
        "blob": blob,
        "exp": exp,
        "ver": ver,
        "connector_id": slot.connector_id,
        "owner": slot.owner,
        "visibility": slot.visibility,
        "single": slot.single,
    }
