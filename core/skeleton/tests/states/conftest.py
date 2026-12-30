"""A stateful in-memory fake Postgres for the subject-keyed state store tests, and the store and
service fixtures the states tests share, with the neutral deferred-call kind ``probe``.

``FakeStatesPg`` models the nine tables :class:`~tai42_skeleton.states.store.
PostgresStatesStore` touches — ``state_declarations``, ``state_templates``, ``state_attachments``,
``state_records``, ``state_subject_aliases``, ``state_applied_ops`` (the idempotency
ledger), ``state_writes`` (the write-provenance ledger), ``state_migrations`` (the migration
history) and ``state_outbox`` (the pending saves: the enqueue, the record apply, the drains and the
guard's held-save read; the calls claim and the operator doors run on real Postgres only) — and
interprets the store's EXACT SQL by normalized text, monkeypatched in over the pooled ``client_ctx``
so the REAL store runs against it with no live database. It is faithful to the Postgres semantics the
store leans on:

* every result set is a deep copy taken when the statement runs, so a row a reader holds is
  a snapshot that later writes never change in place;
* ``transaction()`` snapshots every table on enter and RESTORES them on an exception (a
  real rollback), so a partial-failure write leaves no orphan;
* a statement that RAISES inside a transaction ABORTS it exactly as Postgres does — every
  later statement on that connection fails with ``InFailedSqlTransaction`` until the block
  ends;
* ``clock_timestamp()``/``now()`` advance a monotone clock, so ``extract(epoch FROM
  updated_at)`` returns a strictly increasing ``seq`` — the channel ordering key;
* the record upsert-lock (``ON CONFLICT DO UPDATE SET state = EXCLUDED.state RETURNING …
  (xmax = 0) AS inserted``) reports ``inserted`` true only on a fresh row and leaves an
  existing row's ``updated_at`` untouched, exactly as the no-op update does;
* ``data::jsonb @> %s::jsonb`` containment, keyset tuple comparison over the four subject columns,
  ``json_object_keys`` field counts, ``ON CONFLICT DO NOTHING`` on the op ledger and on the
  record and alias restores, and the ``make_interval`` retention predicates are all modeled.

The primary keys are enforced (a re-insert without ``ON CONFLICT`` raises a real
``UniqueViolation``), so the store's upsert clauses are exercised as written.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from psycopg.errors import InFailedSqlTransaction, UniqueViolation
from psycopg.types.json import Json, Jsonb
from tai42_contract.app import tai42_app
from tai42_contract.tools import RetryLevel
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.time_testing import park_until

import tai42_skeleton.states.store as store_module
from tai42_skeleton.jq_library import evictions as evictions_module
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.outbox import calls as calls_mod
from tai42_skeleton.states.outbox.predicates import DUE, HELD, UNAPPLIED, outstanding_for, status_in, unapplied_for
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.states.service.catalog import CatalogSnapshot
from tai42_skeleton.states.store import PostgresStatesStore

from .._deployment_settings import turn_default_database_on
from .._fakes.client_ctx import serve_fake_postgres
from .._fakes.memory_storage import InMemoryTextStorage
from .._fakes.stored_file_ownership import install_held_stored_files
from .fake_service_store import _CHECK_RESOURCES, FakeStatesStore, _FakeApp
from .owned_rows import ownership_json
from .stored_programs import stored_programs

_BASE_TIME = datetime(2024, 1, 1, tzinfo=UTC)

_DECL_COLS = (
    "name",
    "description",
    "schema",
    "effective_schema",
    "subject_kinds",
    "default_subject_kind",
    "retention_days",
    "updated_at",
    "version",
)


def _unwrap(value: Any) -> Any:
    """The stored Python value behind a psycopg ``Json`` or ``Jsonb`` wrapper (the store wraps
    every json and jsonb parameter); a plain value passes through."""
    return value.obj if isinstance(value, (Json, Jsonb)) else value


def _contains(data: Any, needle: Any) -> bool:
    """The ``@>`` jsonb containment predicate: every member of ``needle`` is present in
    ``data`` (recursively for objects; membership for arrays; equality for scalars)."""
    if isinstance(needle, dict):
        if not isinstance(data, dict):
            return False
        return all(k in data and _contains(data[k], v) for k, v in needle.items())
    if isinstance(needle, list):
        if not isinstance(data, list):
            return False
        return all(any(_contains(item, elem) for item in data) for elem in needle)
    return data == needle


class _FakeTxn:
    """Snapshot-and-restore savepoint: rolls every table back on any exception, and marks
    the connection's transaction block open/closed so an erroring statement inside it
    aborts the block (and a clean exit clears the abort)."""

    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn
        self._pg = conn._pg
        self._snapshot: dict[str, Any] | None = None
        self._outer = False

    async def __aenter__(self) -> _FakeTxn:
        # A nested block is a SAVEPOINT: its exit restores the enclosing block's state.
        self._outer = self._conn.in_transaction
        self._snapshot = self._pg.snapshot()
        self._conn.in_transaction = True
        self._pg.transactions += int(not self._outer)
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        if exc_type is not None and self._snapshot is not None:
            self._pg.restore(self._snapshot)
        self._conn.in_transaction = self._outer
        self._conn.aborted = False
        return False


class _FakeCursor:
    def __init__(self, conn: _FakeConn, *, row_factory: Any = None) -> None:
        self.connection = conn
        self._pg = conn._pg
        self.rowcount = 0
        self._one: Any = None
        self._all: list[Any] = []

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, sql: str, params: Any = ()) -> None:
        if self.connection.aborted:
            raise InFailedSqlTransaction("current transaction is aborted, commands ignored until end of transaction")
        try:
            await self._dispatch(sql, params)
        except Exception:
            if self.connection.in_transaction:
                self.connection.aborted = True
            raise

    async def _dispatch(self, sql: str, params: Any) -> None:
        norm = " ".join(sql.split())
        pg = self._pg
        pg.executed.append((norm, params))
        self._one = None
        self._all = []
        self.rowcount = 0
        handler = _match(norm)
        if handler is None:
            raise AssertionError(f"unhandled SQL in fake: {norm!r}")
        handler(self, pg, norm, params)
        # A result set is a snapshot taken when the statement runs: a row a caller holds never
        # changes under it when a later statement writes the stored row.
        self._one = copy.deepcopy(self._one)
        self._all = copy.deepcopy(self._all)

    async def fetchone(self) -> Any:
        return self._one

    async def fetchall(self) -> list[Any]:
        return list(self._all)

    async def __aiter__(self):
        for row in self._all:
            yield row


class _FakeConn:
    def __init__(self, pg: FakeStatesPg) -> None:
        self._pg = pg
        self.in_transaction = False
        self.aborted = False

    async def __aenter__(self) -> _FakeConn:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    autocommit = False

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value

    def cursor(self, name: str = "", *, row_factory: Any = None) -> _FakeCursor:
        return _FakeCursor(self, row_factory=row_factory)

    def transaction(self) -> _FakeTxn:
        return _FakeTxn(self)


class _FakePool:
    def __init__(self, pg: FakeStatesPg) -> None:
        self._pg = pg

    @asynccontextmanager
    async def connection(self):
        yield _FakeConn(self._pg)


class FakeStatesPg:
    """In-memory stand-in for the seven state-store tables the store's SQL runs against."""

    def __init__(self) -> None:
        self.declarations: dict[str, dict[str, Any]] = {}  # name -> row
        self.templates: dict[str, dict[str, Any]] = {}  # name -> row
        self.attachments: dict[tuple[str, str], dict[str, Any]] = {}  # (state, template) -> row
        self.records: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self.aliases: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self.applied_ops: dict[tuple[str, str, str, str, str, str], datetime] = {}  # record + op_id -> applied_at
        self.writes: list[dict[str, Any]] = []
        self.migrations: list[dict[str, Any]] = []
        self.outbox: dict[int, dict[str, Any]] = {}  # id -> row
        self._outbox_id = 0  # BIGSERIAL: never rewound by a rollback
        self.executed: list[tuple[str, Any]] = []
        self.locked: list[list[str]] = []
        self.lock_timeouts: list[str] = []
        self.advisory_locks: list[str] = []
        self.shared_advisory_locks: list[str] = []
        self.attachment_joins = 0
        self.transactions = 0
        self.library_evictions = 0
        self._clock = 0
        self._write_id = 0
        # ``state_catalog_versions``: a sequence is not transactional, so a rollback (``restore``)
        # never rewinds it.
        self._catalog_version = 0

    async def evict_library(self) -> None:
        """Stand in for the jq library's fleet eviction."""
        self.library_evictions += 1

    # -- clock + ids ---------------------------------------------------------
    def tick(self) -> datetime:
        self._clock += 1
        return _BASE_TIME + timedelta(seconds=self._clock)

    def now(self) -> datetime:
        return self.tick()

    def next_write_id(self) -> int:
        self._write_id += 1
        return self._write_id

    def next_outbox_id(self) -> int:
        """``nextval`` of ``state_outbox.id``: never rewound by a rollback."""
        self._outbox_id += 1
        return self._outbox_id

    def next_catalog_version(self) -> int:
        """``nextval('state_catalog_versions')``: the version every catalog row write takes."""
        self._catalog_version += 1
        return self._catalog_version

    # -- snapshot / restore --------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        return {
            "declarations": copy.deepcopy(self.declarations),
            "templates": copy.deepcopy(self.templates),
            "attachments": copy.deepcopy(self.attachments),
            "records": copy.deepcopy(self.records),
            "aliases": copy.deepcopy(self.aliases),
            "applied_ops": dict(self.applied_ops),
            "writes": copy.deepcopy(self.writes),
            "migrations": copy.deepcopy(self.migrations),
            "outbox": copy.deepcopy(self.outbox),
        }

    def restore(self, snap: dict[str, Any]) -> None:
        self.declarations = snap["declarations"]
        self.templates = snap["templates"]
        self.attachments = snap["attachments"]
        self.records = snap["records"]
        self.aliases = snap["aliases"]
        self.applied_ops = snap["applied_ops"]
        self.writes = snap["writes"]
        self.migrations = snap["migrations"]
        self.outbox = snap["outbox"]

    # -- convenience seeding for tests --------------------------------------
    def seed_declaration(
        self,
        name: str,
        *,
        description: str = "",
        schema: dict[str, Any] | None = None,
        effective_schema: dict[str, Any] | None = None,
        subject_kinds: list[str] | None = None,
        default_subject_kind: str = "thread",
        retention_days: int | None = None,
    ) -> None:
        schema = schema if schema is not None else {"type": "object", "properties": {"n": {"type": "integer"}}}
        effective_schema = effective_schema if effective_schema is not None else schema
        subject_kinds = subject_kinds if subject_kinds is not None else ["thread"]
        self.declarations[name] = {
            "name": name,
            "description": description,
            "schema": schema,
            "effective_schema": effective_schema,
            "subject_kinds": list(subject_kinds),
            "default_subject_kind": default_subject_kind,
            "retention_days": retention_days,
            "updated_at": self.tick(),
            "version": self.next_catalog_version(),
        }

    def seed_record(
        self,
        state: str,
        target_kind: str,
        target_name: str,
        subject_kind: str,
        subject_key: str,
        data: dict[str, Any],
        *,
        updated_at: datetime | None = None,
    ) -> None:
        key = (state, target_kind, target_name, subject_kind, subject_key)
        self.records[key] = {
            "state": state,
            "target_kind": target_kind,
            "target_name": target_name,
            "subject_kind": subject_kind,
            "subject_key": subject_key,
            "data": data,
            "updated_at": updated_at if updated_at is not None else self.tick(),
        }


def _seq(dt: datetime) -> float:
    return dt.timestamp()


# --------------------------------------------------------------------------- #
# The SQL dispatch table: each entry matches a normalized statement and mutates #
# the in-memory tables / stages the row(s) the store then fetches.              #
# --------------------------------------------------------------------------- #
_HANDLERS: list[tuple[Any, Any]] = []


def _on(pattern: str):
    rx = re.compile(pattern)

    def register(fn):
        _HANDLERS.append((rx, fn))
        return fn

    return register


def _match(norm: str):
    for rx, fn in _HANDLERS:
        if rx.match(norm):
            return fn
    return None


# -- declarations ------------------------------------------------------------
@_on(
    r"SELECT name, description, schema, effective_schema, subject_kinds, default_subject_kind, retention_days, "
    r"updated_at, version, ownership FROM state_declarations WHERE name = %s( FOR SHARE)?$"
)
def _get_decl(cur, pg, norm, params):
    (name,) = params
    row = pg.declarations.get(name)
    cur._one = None if row is None else {**row, "ownership": ownership_json(row)}


@_on(r"SELECT version FROM state_declarations WHERE name = %s$")
def _decl_version(cur, pg, norm, params):
    (name,) = params
    row = pg.declarations.get(name)
    cur._one = None if row is None else {"version": row["version"]}


@_on(r"SELECT name FROM state_declarations WHERE name = ANY\(%s\) ORDER BY name FOR SHARE$")
def _share_decls(cur, pg, norm, params):
    (names,) = params
    cur._all = [{"name": n} for n in sorted(names) if n in pg.declarations]


@_on(r"SELECT name, version FROM state_declarations WHERE name = ANY\(%s\)$")
def _decl_versions(cur, pg, norm, params):
    (names,) = params
    cur._all = [{"name": n, "version": pg.declarations[n]["version"]} for n in names if n in pg.declarations]


@_on(r"SELECT version, subject_kinds, default_subject_kind, ownership FROM state_declarations WHERE name = %s$")
def _decl_scalars(cur, pg, norm, params):
    (name,) = params
    row = pg.declarations.get(name)
    cur._one = (
        None
        if row is None
        else {
            "version": row["version"],
            "subject_kinds": list(row["subject_kinds"]),
            "default_subject_kind": row["default_subject_kind"],
            "ownership": ownership_json(row),
        }
    )


@_on(r"SELECT name FROM state_declarations WHERE name = ANY\(%s\) ORDER BY name FOR UPDATE$")
def _lock_decls(cur, pg, norm, params):
    (names,) = params
    pg.locked.append(list(names))
    cur._all = [{"name": n} for n in sorted(names) if n in pg.declarations]


@_on(
    r"SELECT name, description, schema, effective_schema, subject_kinds, default_subject_kind, retention_days, "
    r"updated_at, version, ownership FROM state_declarations ORDER BY name$"
)
def _list_decl(cur, pg, norm, params):
    cur._all = [{**row, "ownership": ownership_json(row)} for _name, row in sorted(pg.declarations.items())]


@_on(r"SELECT name, ownership FROM state_declarations ORDER BY name$")
def _list_decl_ownership(cur, pg, norm, params):
    cur._all = [{"name": name, "ownership": ownership_json(row)} for name, row in sorted(pg.declarations.items())]


@_on(r"UPDATE state_declarations SET ownership = %s, version = nextval\('state_catalog_versions'\) WHERE name = %s$")
def _write_decl_ownership(cur, pg, norm, params):
    ownership, name = params
    row = pg.declarations.get(name)
    cur.rowcount = 0 if row is None else 1
    if row is not None:
        row.update(ownership=_unwrap(ownership), version=pg.next_catalog_version())


@_on(
    r"UPDATE state_declarations SET version = nextval\('state_catalog_versions'\) "
    r"WHERE name IN \(SELECT state FROM state_attachments WHERE template = ANY\(%s\)\)$"
)
def _restamp_attached(cur, pg, norm, params):
    (templates,) = params
    for name in sorted({state for state, template in pg.attachments if template in templates}):
        pg.declarations[name]["version"] = pg.next_catalog_version()


def _upsert_declaration(pg, params):
    (name, description, schema, effective, subject_kinds, default_subject_kind, retention_days, ownership) = params
    row = pg.declarations.get(name)
    values = {
        "name": name,
        "description": description,
        "schema": _unwrap(schema),
        "effective_schema": _unwrap(effective),
        "subject_kinds": list(_unwrap(subject_kinds)),
        "default_subject_kind": default_subject_kind,
        "retention_days": retention_days,
        "ownership": _unwrap(ownership),
        "updated_at": pg.now(),
    }
    if row is None:
        pg.declarations[name] = {**values, "version": pg.next_catalog_version()}
    else:
        row.update(values)
        row["version"] = pg.next_catalog_version()


@_on(
    r"INSERT INTO state_declarations \(name, description, schema, effective_schema, subject_kinds, "
    r"default_subject_kind, retention_days, ownership, updated_at\)"
)
def _insert_decl(cur, pg, norm, params):
    _upsert_declaration(pg, params)
    if norm.endswith("RETURNING version"):
        cur._one = {"version": pg.declarations[params[0]]["version"]}


@_on(r"SELECT effective_schema, subject_kinds, version FROM state_declarations WHERE name = %s FOR UPDATE$")
def _lock_decl_for_guard(cur, pg, norm, params):
    (name,) = params
    row = pg.declarations.get(name)
    cur._one = (
        None
        if row is None
        else {
            "effective_schema": row["effective_schema"],
            "subject_kinds": list(row["subject_kinds"]),
            "version": row["version"],
        }
    )


@_on(
    r"SELECT subject_kind, count\(\*\) AS n FROM state_records WHERE state = %s "
    r"GROUP BY subject_kind( ORDER BY subject_kind)?$"
)
def _per_kind_counts(cur, pg, norm, params):
    (state,) = params
    counts: dict[str, int] = {}
    for rec in pg.records.values():
        if rec["state"] == state:
            counts[rec["subject_kind"]] = counts.get(rec["subject_kind"], 0) + 1
    rows = sorted(counts.items()) if "ORDER BY subject_kind" in norm else counts.items()
    cur._all = [{"subject_kind": k, "n": n} for k, n in rows]


@_on(r"SELECT name FROM state_declarations WHERE name = %s FOR (UPDATE|SHARE)$")
def _lock_decl_name(cur, pg, norm, params):
    (name,) = params
    cur._one = {"name": name} if name in pg.declarations else None


@_on(r"SELECT ownership, effective_schema FROM state_declarations WHERE name = %s$")
def _entry_declaration(cur, pg, norm, params):
    (name,) = params
    row = pg.declarations.get(name)
    cur._one = None if row is None else {"ownership": ownership_json(row), "effective_schema": row["effective_schema"]}


@_on(r"SELECT version, subject_kinds FROM state_declarations WHERE name = %s FOR (SHARE|UPDATE)$")
def _lock_apply_declaration(cur, pg, norm, params):
    # A write path's locked declaration read: the version (the entry key) and the declared
    # subject kinds (in-txn admission).
    (name,) = params
    row = pg.declarations.get(name)
    cur._one = None if row is None else {"version": row["version"], "subject_kinds": list(row["subject_kinds"])}


@_on(
    r"SELECT m\.template, m\.path, m\.parameters, m\.declarations, mo\.version AS template_version, mo\.body, "
    r"mo\.programs, mo\.ownership AS template_ownership FROM state_attachments m "
    r"LEFT JOIN state_templates mo ON mo\.name = m\.template WHERE m\.state = %s "
    r"ORDER BY m\.template$"
)
def _apply_attach_rows(cur, pg, norm, params):
    (state,) = params
    pg.attachment_joins += 1
    rows = []
    for (s, template), attach in pg.attachments.items():
        if s != state:
            continue
        tpl = pg.templates.get(template)
        rows.append(
            {
                "template": template,
                "path": attach["path"],
                "parameters": attach["parameters"],
                "declarations": attach["declarations"],
                "template_version": None if tpl is None else tpl["version"],
                "body": None if tpl is None else tpl["body"],
                "programs": None if tpl is None else stored_programs(tpl),
                "template_ownership": None if tpl is None else ownership_json(tpl),
            }
        )
    rows.sort(key=lambda r: r["template"])
    cur._all = rows


@_on(r"DELETE FROM state_migrations WHERE state = %s$")
def _del_migrations(cur, pg, norm, params):
    (state,) = params
    before = len(pg.migrations)
    pg.migrations = [m for m in pg.migrations if m["state"] != state]
    cur.rowcount = before - len(pg.migrations)


@_on(
    r"INSERT INTO state_migrations "
    r"\(state, from_version, to_version, program, records, door, actor, template, path\)"
)
def _insert_migration(cur, pg, norm, params):
    (state, from_version, to_version, program, records, door, actor, template, path) = params
    pg.migrations.append(
        {
            "state": state,
            "from_version": from_version,
            "to_version": to_version,
            "program": program,
            "records": records,
            "applied_at": pg.now(),
            "door": door,
            "actor": actor,
            "template": template,
            "path": _unwrap(path),
        }
    )


@_on(
    r"SELECT from_version, to_version, program, records, applied_at, door, actor, template, path "
    r"FROM state_migrations WHERE state = %s ORDER BY to_version DESC$"
)
def _list_migrations(cur, pg, norm, params):
    (state,) = params
    rows = sorted((m for m in pg.migrations if m["state"] == state), key=lambda m: -m["to_version"])
    cur._all = [{k: v for k, v in m.items() if k != "state"} for m in rows]


@_on(
    r"UPDATE state_records SET data = %s, updated_at = clock_timestamp\(\) WHERE state = %s AND target_kind = %s "
    r"AND target_name = %s AND subject_kind = %s AND subject_key = %s RETURNING"
)
def _migrate_record(cur, pg, norm, params):
    data, *key = params
    rec = pg.records.get(tuple(key))
    if rec is None:
        return
    rec["data"] = _unwrap(data)
    rec["updated_at"] = pg.tick()
    cur._one = {"seq": rec["updated_at"].timestamp()}


@_on(r"DELETE FROM state_writes WHERE state = %s$")
def _del_writes(cur, pg, norm, params):
    (state,) = params
    before = len(pg.writes)
    pg.writes = [w for w in pg.writes if w["state"] != state]
    cur.rowcount = before - len(pg.writes)


@_on(r"DELETE FROM state_subject_aliases WHERE state = %s$")
def _del_aliases_state(cur, pg, norm, params):
    (state,) = params
    pg.aliases = {k: v for k, v in pg.aliases.items() if v["state"] != state}


@_on(r"DELETE FROM state_records WHERE state = %s$")
def _del_records_state(cur, pg, norm, params):
    (state,) = params
    pg.records = {k: v for k, v in pg.records.items() if v["state"] != state}


@_on(r"DELETE FROM state_attachments WHERE state = %s$")
def _del_attachments_state(cur, pg, norm, params):
    (state,) = params
    kept = {k: v for k, v in pg.attachments.items() if v["state"] != state}
    cur.rowcount = len(pg.attachments) - len(kept)
    pg.attachments = kept


@_on(r"DELETE FROM state_declarations WHERE name = %s$")
def _del_decl(cur, pg, norm, params):
    (name,) = params
    pg.declarations.pop(name, None)


@_on(r"SELECT count\(\*\) AS n FROM state_records WHERE state = %s$")
def _count_records(cur, pg, norm, params):
    (state,) = params
    cur._one = {"n": sum(1 for r in pg.records.values() if r["state"] == state)}


@_on(
    r"SELECT target_name, count\(\*\) AS n FROM state_records "
    r"WHERE target_kind = %s AND target_name = ANY\(%s\) GROUP BY target_name$"
)
def _count_for_targets(cur, pg, norm, params):
    tk, names = params
    counts: dict[str, int] = {}
    for r in pg.records.values():
        if r["target_kind"] == tk and r["target_name"] in names:
            counts[r["target_name"]] = counts.get(r["target_name"], 0) + 1
    cur._all = [{"target_name": name, "n": n} for name, n in counts.items()]


@_on(
    r"SELECT key, count\(\*\) AS n FROM state_records, json_object_keys\(data\) AS key WHERE state = %s "
    r"GROUP BY key$"
)
def _field_stats_keys(cur, pg, norm, params):
    (state,) = params
    counts: dict[str, int] = {}
    for rec in pg.records.values():
        if rec["state"] != state:
            continue
        for key in rec["data"]:
            counts[key] = counts.get(key, 0) + 1
    cur._all = [{"key": k, "n": n} for k, n in counts.items()]


# -- templates -----------------------------------------------------------------
def _template_row(row):
    return {
        "id": row["name"],
        "jq_source": None,
        **row,
        "programs": stored_programs(row),
        "ownership": ownership_json(row),
    }


@_on(
    r"SELECT name, id, body, programs, jq_source, ownership, shipped_hash, updated_at, version FROM state_templates "
    r"WHERE name = %s$"
)
def _get_template(cur, pg, norm, params):
    (name,) = params
    row = pg.templates.get(name)
    cur._one = None if row is None else _template_row(row)


@_on(r"SELECT version FROM state_templates WHERE name = %s$")
def _template_version(cur, pg, norm, params):
    (name,) = params
    row = pg.templates.get(name)
    cur._one = None if row is None else {"version": row["version"]}


@_on(
    r"SELECT name, id, body, programs, jq_source, ownership, shipped_hash, updated_at, version FROM state_templates "
    r"ORDER BY name$"
)
def _list_templates(cur, pg, norm, params):
    cur._all = [_template_row(row) for _name, row in sorted(pg.templates.items())]


@_on(r"SELECT name, id FROM state_templates WHERE name = ANY\(%s\)$")
def _template_ids(cur, pg, norm, params):
    (names,) = params
    cur._all = [{"name": name, "id": row.get("id", name)} for name, row in pg.templates.items() if name in names]


@_on(r"SELECT name, ownership FROM state_templates ORDER BY name$")
def _list_template_ownership(cur, pg, norm, params):
    cur._all = [{"name": name, "ownership": ownership_json(row)} for name, row in sorted(pg.templates.items())]


@_on(r"UPDATE state_templates SET ownership = %s, version = nextval\('state_catalog_versions'\) WHERE name = %s$")
def _write_template_ownership(cur, pg, norm, params):
    ownership, name = params
    row = pg.templates.get(name)
    cur.rowcount = 0 if row is None else 1
    if row is not None:
        row.update(ownership=_unwrap(ownership), version=pg.next_catalog_version())


@_on(r"SELECT name FROM state_templates WHERE name = %s FOR SHARE$")
def _share_template(cur, pg, norm, params):
    (name,) = params
    cur._one = {"name": name} if name in pg.templates else None


@_on(r"DELETE FROM state_templates WHERE name = ANY\(%s\)$")
def _delete_templates(cur, pg, norm, params):
    (names,) = params
    pg.templates = {name: row for name, row in pg.templates.items() if name not in names}


@_on(r"SELECT DISTINCT state FROM state_attachments WHERE template = ANY\(%s\)$")
def _attached_states(cur, pg, norm, params):
    (templates,) = params
    cur._all = [{"state": s} for s in {state for state, template in pg.attachments if template in templates}]


@_on(
    r"SELECT t\.name AS template, m\.state FROM state_attachments m JOIN state_templates t ON t\.id = m\.template_id "
    r"WHERE t\.name = ANY\(%s\) ORDER BY t\.name, m\.state$"
)
def _list_states_attaching(cur, pg, norm, params):
    (templates,) = params
    names = {row.get("id", name): name for name, row in pg.templates.items() if name in templates}
    held = sorted((names[_record_of(row)], row["state"]) for row in pg.attachments.values() if _record_of(row) in names)
    cur._all = [{"template": template, "state": state} for template, state in held]


@_on(r"SELECT template_id, array_agg\(state\) AS states FROM state_attachments GROUP BY template_id$")
def _attached_template_states(cur, pg, norm, params):
    held: dict[str, list[str]] = {}
    for _key, row in sorted(pg.attachments.items()):
        held.setdefault(_record_of(row), []).append(row["state"])
    cur._all = [{"template_id": template_id, "states": states} for template_id, states in held.items()]


@_on(
    r"INSERT INTO state_templates \(name, id, body, programs, jq_source, ownership, shipped_hash, updated_at\) "
    r"VALUES \(%s, %s, %s, %s, %s, %s, %s, now\(\)\) "
    r"ON CONFLICT \(name\) DO UPDATE SET body = EXCLUDED\.body, programs = EXCLUDED\.programs, "
    r"jq_source = EXCLUDED\.jq_source, ownership = EXCLUDED\.ownership, "
    r"shipped_hash = EXCLUDED\.shipped_hash, updated_at = now\(\), "
    r"version = nextval\('state_catalog_versions'\) RETURNING version$"
)
def _upsert_template(cur, pg, norm, params):
    name, drawn, body, programs, jq_source, ownership, shipped_hash = params
    row = pg.templates.get(name)
    values = {
        "name": name,
        "body": _unwrap(body),
        "programs": _unwrap(programs),
        "jq_source": jq_source,
        "ownership": _unwrap(ownership),
        "shipped_hash": shipped_hash,
        "updated_at": pg.now(),
    }
    if row is None:
        pg.templates[name] = {**values, "id": drawn, "version": pg.next_catalog_version()}
    else:
        row.update(values)
        row["version"] = pg.next_catalog_version()
    cur._one = {"version": pg.templates[name]["version"]}


# -- attachments ------------------------------------------------------------------
def _record_of(row):
    """The template record an attachment row was made to; one a test stores without it, the one of its name."""
    return row.get("template_id", row["template"])


_ATTACH_COLS = ("state", "template", "template_id", "path", "parameters", "declarations", "updated_at")


@_on(
    r"SELECT state, template, template_id, path, parameters, declarations, updated_at FROM state_attachments "
    r"WHERE state = %s AND template = %s$"
)
def _get_attach(cur, pg, norm, params):
    state, template = params
    cur._one = pg.attachments.get((state, template))


@_on(
    r"SELECT state, template, template_id, path, parameters, declarations, updated_at FROM state_attachments "
    r"WHERE state = %s ORDER BY template$"
)
def _list_attachments_for_state(cur, pg, norm, params):
    (state,) = params
    rows = [v for (s, _m), v in pg.attachments.items() if s == state]
    cur._all = sorted(rows, key=lambda r: r["template"])


@_on(
    r"SELECT state, template, template_id, path, parameters, declarations, updated_at FROM state_attachments "
    r"WHERE template = %s ORDER BY state$"
)
def _list_attachments_of_template(cur, pg, norm, params):
    (template,) = params
    rows = [v for (_s, m), v in pg.attachments.items() if m == template]
    cur._all = sorted(rows, key=lambda r: r["state"])


@_on(
    r"SELECT state, template, template_id, path, parameters, declarations, updated_at FROM state_attachments "
    r"WHERE template_id = %s ORDER BY state$"
)
def _list_attachments_to_record(cur, pg, norm, params):
    (template_id,) = params
    cur._all = sorted((v for v in pg.attachments.values() if _record_of(v) == template_id), key=lambda r: r["state"])


@_on(
    r"SELECT state, template, template_id, path, parameters, declarations, updated_at FROM state_attachments "
    r"ORDER BY state, template$"
)
def _list_all_attachments(cur, pg, norm, params):
    cur._all = sorted(pg.attachments.values(), key=lambda r: (r["state"], r["template"]))


@_on(
    r"SELECT m\.state, m\.template, m\.path, m\.parameters, m\.declarations, mo\.body, "
    r"mo\.programs, d\.ownership AS state_ownership, mo\.ownership AS template_ownership FROM state_attachments m "
    r"JOIN state_templates mo ON mo\.name = m\.template JOIN state_declarations d ON d\.name = m\.state "
    r"ORDER BY m\.state, m\.template$"
)
def _attached_programs(cur, pg, norm, params):
    cur._all = [
        {
            "state": state,
            "template": template,
            "path": attach["path"],
            "parameters": attach["parameters"],
            "declarations": attach["declarations"],
            "body": pg.templates[template]["body"],
            "programs": stored_programs(pg.templates[template]),
            "state_ownership": ownership_json(pg.declarations[state]),
            "template_ownership": ownership_json(pg.templates[template]),
        }
        for (state, template), attach in sorted(pg.attachments.items())
        if template in pg.templates
    ]


@_on(r"INSERT INTO state_attachments \(state, template, template_id, path, parameters, declarations, updated_at\)")
def _upsert_attach(cur, pg, norm, params):
    state, template, template_id, path, parameters, declarations = params
    key = (state, template)
    values = {
        "state": state,
        "template": template,
        "template_id": template_id,
        "path": _unwrap(path),
        "parameters": _unwrap(parameters),
        "declarations": _unwrap(declarations),
        "updated_at": pg.now(),
    }
    if key in pg.attachments:
        pg.attachments[key].update(values)
    else:
        pg.attachments[key] = values


@_on(r"UPDATE state_attachments SET declarations = %s, updated_at = now\(\) WHERE state = %s AND template = %s$")
def _update_attach_declarations(cur, pg, norm, params):
    declarations, state, template = params
    row = pg.attachments.get((state, template))
    if row is not None:
        row["declarations"] = _unwrap(declarations)
        row["updated_at"] = pg.now()
        cur.rowcount = 1


@_on(r"DELETE FROM state_attachments WHERE state = %s AND template = %s$")
def _delete_attach(cur, pg, norm, params):
    state, template = params
    cur.rowcount = 1 if pg.attachments.pop((state, template), None) is not None else 0


@_on(
    r"UPDATE state_declarations SET effective_schema = %s, updated_at = now\(\), "
    r"version = nextval\('state_catalog_versions'\) WHERE name = %s RETURNING version$"
)
def _update_effective_schema(cur, pg, norm, params):
    effective, name = params
    row = pg.declarations.get(name)
    if row is not None:
        row["effective_schema"] = _unwrap(effective)
        row["updated_at"] = pg.now()
        row["version"] = pg.next_catalog_version()
        cur.rowcount = 1
        cur._one = {"version": row["version"]}


# -- alias resolution --------------------------------------------------------
@_on(
    r"SELECT canonical_kind, canonical_key FROM state_subject_aliases WHERE state = %s AND target_kind = %s "
    r"AND target_name = %s AND alias_kind = %s AND alias_key = %s$"
)
def _resolve_alias(cur, pg, norm, params):
    state, tk, tn, ak, akey = params
    row = pg.aliases.get((state, tk, tn, ak, akey))
    cur._one = (
        None
        if row is None
        else {
            "canonical_kind": row["canonical_kind"],
            "canonical_key": row["canonical_key"],
        }
    )


# -- record reads ------------------------------------------------------------
_RECORD_VIEW = (
    "WITH canonical AS (SELECT COALESCE(a.canonical_kind, %(kind)s) AS kind, "
    "COALESCE(a.canonical_key, %(key)s) AS key FROM (SELECT 1) AS one LEFT JOIN state_subject_aliases a "
    "ON a.state = %(state)s AND a.target_kind = %(tk)s AND a.target_name = %(tn)s "
    "AND a.alias_kind = %(kind)s AND a.alias_key = %(key)s) "
    "SELECT c.kind, c.key, r.data, extract(epoch FROM r.updated_at)::float8 AS seq, "
    "COALESCE((SELECT json_agg(json_build_array(f.alias_kind, f.alias_key) "
    "ORDER BY f.alias_kind, f.alias_key) FROM state_subject_aliases f "
    "WHERE f.state = %(state)s AND f.target_kind = %(tk)s AND f.target_name = %(tn)s "
    "AND f.canonical_kind = c.kind AND f.canonical_key = c.key), '[]'::json) AS folded_from"
)
_RECORD_VIEW_PENDING = (
    ", EXISTS (SELECT 1 FROM state_outbox WHERE record_keys && %(keys)s::text[] "  # noqa: S608 a fake-store match pattern, never executed
    f"AND {unapplied_for('%(turn)s::text')}) AS outbox_pending"
)
_RECORD_VIEW_FROM = (
    " FROM canonical c LEFT JOIN state_records r "
    "ON r.state = %(state)s AND r.target_kind = %(tk)s AND r.target_name = %(tn)s "
    "AND r.subject_kind = c.kind AND r.subject_key = c.key"
)


@_on(f"^{re.escape(_RECORD_VIEW)}(?P<pending>{re.escape(_RECORD_VIEW_PENDING)})?{re.escape(_RECORD_VIEW_FROM)}$")
def _record_view(cur, pg, norm, params):
    scope = (params["state"], params["tk"], params["tn"])
    alias = pg.aliases.get((*scope, params["kind"], params["key"]))
    name = (params["kind"], params["key"]) if alias is None else (alias["canonical_kind"], alias["canonical_key"])
    record = pg.records.get((*scope, *name))
    cur._one = {
        "kind": name[0],
        "key": name[1],
        "data": None if record is None else record["data"],
        "seq": None if record is None else _seq(record["updated_at"]),
        "folded_from": sorted(
            [key[3], key[4]]
            for key, row in pg.aliases.items()
            if key[:3] == scope and (row["canonical_kind"], row["canonical_key"]) == name
        ),
    }
    if _RECORD_VIEW_PENDING in norm:
        cur._one["outbox_pending"] = any(
            _unapplied(o) and not _held_for(o, params["turn"]) and _overlaps(o["record_keys"], params["keys"])
            for o in pg.outbox.values()
        )


@_on(
    r"SELECT n\.place, a\.canonical_kind, a\.canonical_key FROM unnest\(%s::text\[\], %s::text\[\], %s::text\[\], "
    r"%s::text\[\], %s::text\[\]\) WITH ORDINALITY "
    r"AS n\(state, target_kind, target_name, alias_kind, alias_key, place\) "
    r"JOIN state_subject_aliases a USING \(state, target_kind, target_name, alias_kind, alias_key\)$"
)
def _survivors_of(cur, pg, norm, params):
    cur._all = [
        {"place": place, "canonical_kind": row["canonical_kind"], "canonical_key": row["canonical_key"]}
        for place, name in enumerate(zip(*params, strict=True), start=1)
        if (row := pg.aliases.get(name)) is not None
    ]


@_on(
    r"SELECT target_kind, target_name, subject_kind, subject_key FROM unnest\(%s::text\[\], %s::text\[\], "
    r"%s::text\[\], %s::text\[\]\) AS n\(target_kind, target_name, subject_kind, subject_key\) "
    r"JOIN state_records r USING \(target_kind, target_name, subject_kind, subject_key\) WHERE r\.state = %s$"
)
def _subjects_with_a_record(cur, pg, norm, params):
    *columns, state = params
    cur._all = [
        dict(zip(("target_kind", "target_name", "subject_kind", "subject_key"), name, strict=True))
        for name in zip(*columns, strict=True)
        if (state, *name) in pg.records
    ]


@_on(
    r"SELECT target_kind, target_name, subject_kind, subject_key, data FROM state_records WHERE state = %s "
    r"ORDER BY target_kind, target_name, subject_kind, subject_key$"
)
def _export_records(cur, pg, norm, params):
    (state,) = params
    rows = [r for r in pg.records.values() if r["state"] == state]
    rows.sort(key=lambda r: (r["target_kind"], r["target_name"], r["subject_kind"], r["subject_key"]))
    cur._all = [
        {
            "target_kind": r["target_kind"],
            "target_name": r["target_name"],
            "subject_kind": r["subject_kind"],
            "subject_key": r["subject_key"],
            "data": r["data"],
        }
        for r in rows
    ]


@_on(
    r"SELECT target_kind, target_name, alias_kind, alias_key, canonical_kind, canonical_key, mode "
    r"FROM state_subject_aliases WHERE state = %s( ORDER BY target_kind, target_name, alias_kind, alias_key)?$"
)
def _list_aliases(cur, pg, norm, params):
    (state,) = params
    rows = [v for v in pg.aliases.values() if v["state"] == state]
    rows.sort(key=lambda r: (r["target_kind"], r["target_name"], r["alias_kind"], r["alias_key"]))
    cur._all = [
        {
            k: r[k]
            for k in (
                "target_kind",
                "target_name",
                "alias_kind",
                "alias_key",
                "canonical_kind",
                "canonical_key",
                "mode",
            )
        }
        for r in rows
    ]


# -- write ledger ------------------------------------------------------------
@_on(
    r"INSERT INTO state_writes \(state, target_kind, target_name, subject_kind, subject_key, seq, at, door, "
    r"actor, consumer, meta, run_id, turn_id, inbound_id, paths, op_id\)"
)
def _insert_write(cur, pg, norm, params):
    (state, tk, tn, kind, key, seq, door, actor, consumer, meta, run_id, turn_id, inbound_id, paths, op_id) = params
    pg.writes.append(
        {
            "id": pg.next_write_id(),
            "state": state,
            "target_kind": tk,
            "target_name": tn,
            "subject_kind": kind,
            "subject_key": key,
            "seq": seq,
            "at": pg.now(),
            "door": door,
            "actor": actor,
            "consumer": consumer,
            "meta": _unwrap(meta) if meta is not None else None,
            "run_id": run_id,
            "turn_id": turn_id,
            "inbound_id": inbound_id,
            "paths": _unwrap(paths),
            "op_id": op_id,
        }
    )


# -- record writes -----------------------------------------------------------
@_on(
    r"INSERT INTO state_records \(state, target_kind, target_name, subject_kind, subject_key, data, updated_at\) "
    r"VALUES \(%s, %s, %s, %s, %s, %s, clock_timestamp\(\)\) ON CONFLICT"
)
def _upsert_record_data(cur, pg, norm, params):
    # replace / restore / fold-merge: writes data + a fresh updated_at; ``DO NOTHING`` leaves a
    # stored row as it is and returns no row.
    state, tk, tn, kind, key, data = params
    rkey = (state, tk, tn, kind, key)
    row = pg.records.get(rkey)
    if row is not None and "DO NOTHING" in norm:
        cur._one = None
        return
    stamp = pg.now()
    if row is None:
        pg.records[rkey] = {
            "state": state,
            "target_kind": tk,
            "target_name": tn,
            "subject_kind": kind,
            "subject_key": key,
            "data": _unwrap(data),
            "updated_at": stamp,
        }
    else:
        row["data"] = _unwrap(data)
        row["updated_at"] = stamp
    cur._one = {"seq": _seq(pg.records[rkey]["updated_at"])}


@_on(
    r"INSERT INTO state_records \(state, target_kind, target_name, subject_kind, subject_key, data, updated_at\) "
    r"VALUES \(%s, %s, %s, %s, %s, '\{\}', clock_timestamp\(\)\) ON CONFLICT"
)
def _upsert_record_lock(cur, pg, norm, params):
    # apply_ops upsert-lock: fresh row gets '{}' + new stamp (inserted=True); an existing
    # row is a no-op update (DO UPDATE SET state = EXCLUDED.state) keeping its updated_at.
    state, tk, tn, kind, key = params
    rkey = (state, tk, tn, kind, key)
    row = pg.records.get(rkey)
    if row is None:
        pg.records[rkey] = {
            "state": state,
            "target_kind": tk,
            "target_name": tn,
            "subject_kind": kind,
            "subject_key": key,
            "data": {},
            "updated_at": pg.now(),
        }
        row = pg.records[rkey]
        inserted = True
    else:
        inserted = False
    cur._one = {"data": row["data"], "seq": _seq(row["updated_at"]), "inserted": inserted}


@_on(
    r"UPDATE state_records SET data = %s, updated_at = clock_timestamp\(\) WHERE state = %s AND target_kind = %s "
    r"AND target_name = %s AND subject_kind = %s AND subject_key = %s RETURNING"
)
def _update_record_data(cur, pg, norm, params):
    data, state, tk, tn, kind, key = params
    rkey = (state, tk, tn, kind, key)
    row = pg.records.get(rkey)
    if row is not None:
        row["data"] = _unwrap(data)
        row["updated_at"] = pg.now()
        cur._one = {"seq": _seq(row["updated_at"])}
        cur.rowcount = 1


@_on(
    r"SELECT state FROM state_records WHERE target_kind = %s AND target_name = %s AND subject_kind = %s "
    r"AND subject_key = %s UNION SELECT state FROM state_subject_aliases WHERE target_kind = %s "
    r"AND target_name = %s AND alias_kind = %s AND alias_key = %s UNION SELECT state FROM state_subject_aliases "
    r"WHERE target_kind = %s AND target_name = %s AND canonical_kind = %s AND canonical_key = %s$"
)
def _clear_subject_states(cur, pg, norm, params):
    # The cross-state clear's candidate states: every state the subject holds a record in, or is an
    # alias or the survivor of one in. A UNION of distinct states (Postgres de-duplicates), order-independent.
    tk, tn, kind, key = params[:4]
    states: set[str] = set()
    for rec in pg.records.values():
        if (rec["target_kind"], rec["target_name"], rec["subject_kind"], rec["subject_key"]) == (tk, tn, kind, key):
            states.add(rec["state"])
    for alias in pg.aliases.values():
        names = ((alias["alias_kind"], alias["alias_key"]), (alias["canonical_kind"], alias["canonical_key"]))
        if (alias["target_kind"], alias["target_name"]) == (tk, tn) and (kind, key) in names:
            states.add(alias["state"])
    cur._all = [{"state": s} for s in sorted(states)]


@_on(
    r"DELETE FROM state_records WHERE state = %s AND target_kind = %s AND target_name = %s AND subject_kind = %s "
    r"AND subject_key = %s$"
)
def _delete_record(cur, pg, norm, params):
    rkey = tuple(params)
    cur.rowcount = 1 if pg.records.pop(rkey, None) is not None else 0


@_on(
    r"WITH upd AS \(UPDATE state_records SET data = %s, updated_at = clock_timestamp\(\) "
    r"WHERE state = %s AND target_kind = %s AND target_name = %s AND subject_kind = %s AND subject_key = %s "
    r"RETURNING extract\(epoch FROM updated_at\)::float8 AS seq\), w AS \(INSERT INTO state_writes "
    r"\(state, target_kind, target_name, subject_kind, subject_key, seq, at, door, actor, consumer, meta, "
    r"run_id, turn_id, inbound_id, paths, op_id\) "
    r"SELECT %s, %s, %s, %s, %s, \(SELECT seq FROM upd\), now\(\), %s, %s, %s, %s, %s, %s, %s, %s, %s\) "
    r"SELECT seq FROM upd$"
)
def _apply_ops_write_cte(cur, pg, norm, params):
    # ``apply_ops``'s data-modifying CTE: the record UPDATE (returning the fresh seq) and the
    # ``state_writes`` provenance row (seq = the UPDATE's) as one statement. Postgres runs both
    # data-modifying sub-queries to completion, and the outer ``SELECT seq FROM upd`` returns seq.
    (
        data,
        u_state,
        u_tk,
        u_tn,
        u_kind,
        u_key,
        w_state,
        w_tk,
        w_tn,
        w_kind,
        w_key,
        door,
        actor,
        consumer,
        meta,
        run_id,
        turn_id,
        inbound_id,
        paths,
        op_id,
    ) = params
    row = pg.records.get((u_state, u_tk, u_tn, u_kind, u_key))
    if row is None:
        return  # no record to update — upd is empty, seq NULL (never reached: the upsert-lock made it)
    row["data"] = _unwrap(data)
    row["updated_at"] = pg.now()
    seq = _seq(row["updated_at"])
    cur._one = {"seq": seq}
    cur.rowcount = 1
    pg.writes.append(
        {
            "id": pg.next_write_id(),
            "state": w_state,
            "target_kind": w_tk,
            "target_name": w_tn,
            "subject_kind": w_kind,
            "subject_key": w_key,
            "seq": seq,
            "at": pg.now(),
            "door": door,
            "actor": actor,
            "consumer": consumer,
            "meta": _unwrap(meta) if meta is not None else None,
            "run_id": run_id,
            "turn_id": turn_id,
            "inbound_id": inbound_id,
            "paths": _unwrap(paths),
            "op_id": op_id,
        }
    )


# -- op ledger ---------------------------------------------------------------
_LEDGER_KEY = (
    r"state = %s AND target_kind = %s AND target_name = %s AND subject_kind = %s AND subject_key = %s AND op_id = %s"
)


@_on(rf"SELECT 1 AS present FROM state_applied_ops WHERE {_LEDGER_KEY}$")  # noqa: S608 a fake-store match pattern, never executed
def _select_applied_op(cur, pg, norm, params):
    cur._one = {"present": 1} if tuple(params) in pg.applied_ops else None


@_on(
    r"INSERT INTO state_applied_ops \(state, target_kind, target_name, subject_kind, subject_key, op_id, applied_at\) "
    r"VALUES \(%s, %s, %s, %s, %s, %s, now\(\)\) ON CONFLICT DO NOTHING$"
)
def _insert_applied_op(cur, pg, norm, params):
    if tuple(params) in pg.applied_ops:
        cur.rowcount = 0
    else:
        pg.applied_ops[tuple(params)] = pg.now()
        cur.rowcount = 1


@_on(rf"DELETE FROM state_applied_ops WHERE {_LEDGER_KEY}$")  # noqa: S608 a fake-store match pattern, never executed
def _delete_applied_op(cur, pg, norm, params):
    cur.rowcount = int(pg.applied_ops.pop(tuple(params), None) is not None)


@_on(r"DELETE FROM state_applied_ops WHERE state = %s$")
def _del_applied_ops_state(cur, pg, norm, params):
    (state,) = params
    kept = {key: at for key, at in pg.applied_ops.items() if key[0] != state}
    cur.rowcount = len(pg.applied_ops) - len(kept)
    pg.applied_ops = kept


@_on(
    r"INSERT INTO state_applied_ops \(state, target_kind, target_name, subject_kind, subject_key, op_id, applied_at\) "
    r"SELECT state, target_kind, target_name, %s, %s, op_id, applied_at FROM state_applied_ops WHERE state = %s "
    r"AND target_kind = %s AND target_name = %s AND subject_kind = %s AND subject_key = %s ON CONFLICT DO NOTHING$"
)
def _copy_applied_ops(cur, pg, norm, params):
    kind, key, *folded = params
    for (*record, op_id), at in list(pg.applied_ops.items()):
        if record == folded:
            pg.applied_ops.setdefault((*record[:3], kind, key, op_id), at)


@_on(
    r"DELETE FROM state_applied_ops "
    r"WHERE applied_at < now\(\) - least\(make_interval\(days => %s\), now\(\) - to_timestamp\(0\)\)$"
)
def _prune_applied_ops(cur, pg, norm, params):
    (days,) = params
    now = pg.now()
    victims = [op for op, at in pg.applied_ops.items() if _older_than(now, at, days)]
    for op in victims:
        del pg.applied_ops[op]
    cur.rowcount = len(victims)


def _older_than(now: datetime, at: datetime, days: int) -> bool:
    """``now - at > make_interval(days => days)``: Postgres holds windows a ``timedelta`` cannot."""
    return (now - at).total_seconds() > days * 86400


# -- fold --------------------------------------------------------------------
@_on(
    r"SELECT data FROM state_records WHERE state = %s AND target_kind = %s AND target_name = %s "
    r"AND subject_kind = %s AND subject_key = %s$"
)
def _select_record_data(cur, pg, norm, params):
    rkey = tuple(params)
    row = pg.records.get(rkey)
    cur._one = None if row is None else {"data": row["data"]}


@_on(
    r"INSERT INTO state_subject_aliases \(state, target_kind, target_name, alias_kind, alias_key, canonical_kind, "
    r"canonical_key, mode\) VALUES \(%s, %s, %s, %s, %s, %s, %s, %s\)$"
)
def _insert_alias(cur, pg, norm, params):
    state, tk, tn, ak, akey, ck, ckey, mode = params
    key = (state, tk, tn, ak, akey)
    values = {
        "state": state,
        "target_kind": tk,
        "target_name": tn,
        "alias_kind": ak,
        "alias_key": akey,
        "canonical_kind": ck,
        "canonical_key": ckey,
        "mode": mode,
    }
    cur.rowcount = 1
    if key in pg.aliases:
        raise UniqueViolation()
    pg.aliases[key] = values


@_on(
    r"INSERT INTO state_subject_aliases \(state, target_kind, target_name, alias_kind, alias_key, canonical_kind, "
    r"canonical_key, mode\) SELECT %s, n\.\* FROM unnest\((%s::text\[\],? ?){7}\) AS n "
    r"ON CONFLICT \(state, target_kind, target_name, alias_kind, alias_key\) DO UPDATE SET "
    r"canonical_kind = EXCLUDED\.canonical_kind, canonical_key = EXCLUDED\.canonical_key, mode = EXCLUDED\.mode$"
)
def _restore_aliases(cur, pg, norm, params):
    state, *columns = params
    names = ("target_kind", "target_name", "alias_kind", "alias_key", "canonical_kind", "canonical_key", "mode")
    for values in zip(*columns, strict=True):
        pg.aliases[(state, *values[:4])] = {"state": state, **dict(zip(names, values, strict=True))}


@_on(
    r"UPDATE state_subject_aliases SET canonical_kind = %s, canonical_key = %s WHERE state = %s AND target_kind = %s "
    r"AND target_name = %s AND canonical_kind = %s AND canonical_key = %s$"
)
def _flatten_aliases(cur, pg, norm, params):
    new_ck, new_ckey, state, tk, tn, old_ck, old_ckey = params
    n = 0
    for v in pg.aliases.values():
        if (
            v["state"] == state
            and v["target_kind"] == tk
            and v["target_name"] == tn
            and v["canonical_kind"] == old_ck
            and v["canonical_key"] == old_ckey
        ):
            v["canonical_kind"] = new_ck
            v["canonical_key"] = new_ckey
            n += 1
    cur.rowcount = n


@_on(
    r"DELETE FROM state_subject_aliases WHERE state = %s AND target_kind = %s AND target_name = %s "
    r"AND canonical_kind = %s AND canonical_key = %s$"
)
def _delete_aliases_by_canonical(cur, pg, norm, params):
    state, tk, tn, ck, ckey = params
    victims = [
        k
        for k, v in pg.aliases.items()
        if v["state"] == state
        and v["target_kind"] == tk
        and v["target_name"] == tn
        and v["canonical_kind"] == ck
        and v["canonical_key"] == ckey
    ]
    for k in victims:
        del pg.aliases[k]
    cur.rowcount = len(victims)


# -- listing / search --------------------------------------------------------
def _subject_page(pg, state, after, limit, *, kind=None, containment=None):
    rows = [r for r in pg.records.values() if r["state"] == state]
    if kind is not None:
        rows = [r for r in rows if r["subject_kind"] == kind]
    if containment is not None:
        rows = [r for r in rows if _contains(r["data"], containment)]
    rows.sort(key=lambda r: (r["target_kind"], r["target_name"], r["subject_kind"], r["subject_key"]))
    out = []
    for r in rows:
        ident = (r["target_kind"], r["target_name"], r["subject_kind"], r["subject_key"])
        if ident > tuple(after):
            out.append(
                {
                    "target_kind": r["target_kind"],
                    "target_name": r["target_name"],
                    "subject_kind": r["subject_kind"],
                    "subject_key": r["subject_key"],
                    "updated_at": _seq(r["updated_at"]),
                }
            )
        if len(out) >= limit:
            break
    return out


@_on(
    r"SELECT target_kind, target_name, subject_kind, subject_key, extract\(epoch FROM updated_at\)::float8 "
    r"AS updated_at FROM state_records WHERE state = %s "
    r"AND \(target_kind, target_name, subject_kind, subject_key\) > \(%s, %s, %s, %s\) "
    r"ORDER BY target_kind, target_name, subject_kind, subject_key LIMIT %s$"
)
def _list_subjects_all(cur, pg, norm, params):
    state, t0, t1, t2, t3, limit = params
    cur._all = _subject_page(pg, state, (t0, t1, t2, t3), limit)


@_on(
    r"SELECT target_kind, target_name, subject_kind, subject_key, extract\(epoch FROM updated_at\)::float8 "
    r"AS updated_at FROM state_records WHERE state = %s "
    r"AND \(target_kind, target_name, subject_kind, subject_key\) > \(%s, %s, %s, %s\) "
    r"AND subject_kind = %s ORDER BY target_kind, target_name, subject_kind, subject_key LIMIT %s$"
)
def _list_subjects_kind(cur, pg, norm, params):
    state, t0, t1, t2, t3, kind, limit = params
    cur._all = _subject_page(pg, state, (t0, t1, t2, t3), limit, kind=kind)


@_on(
    r"SELECT target_kind, target_name, subject_kind, subject_key, extract\(epoch FROM updated_at\)::float8 "
    r"AS updated_at FROM state_records WHERE state = %s "
    r"AND \(target_kind, target_name, subject_kind, subject_key\) > \(%s, %s, %s, %s\) "
    r"AND data::jsonb @> %s::jsonb ORDER BY target_kind, target_name, subject_kind, subject_key LIMIT %s$"
)
def _search_records(cur, pg, norm, params):
    state, t0, t1, t2, t3, containment, limit = params
    cur._all = _subject_page(pg, state, (t0, t1, t2, t3), limit, containment=_unwrap(containment))


def _record_page(pg, state, after, limit, *, kind=None):
    """The subject page plus each row's ``data`` document — the ``list_records`` projection."""
    rows = [r for r in pg.records.values() if r["state"] == state]
    if kind is not None:
        rows = [r for r in rows if r["subject_kind"] == kind]
    rows.sort(key=lambda r: (r["target_kind"], r["target_name"], r["subject_kind"], r["subject_key"]))
    out = []
    for r in rows:
        ident = (r["target_kind"], r["target_name"], r["subject_kind"], r["subject_key"])
        if ident > tuple(after):
            out.append(
                {
                    "target_kind": r["target_kind"],
                    "target_name": r["target_name"],
                    "subject_kind": r["subject_kind"],
                    "subject_key": r["subject_key"],
                    "data": r["data"],
                    "updated_at": _seq(r["updated_at"]),
                }
            )
        if len(out) >= limit:
            break
    return out


@_on(
    r"SELECT target_kind, target_name, subject_kind, subject_key, data, extract\(epoch FROM updated_at\)::float8 "
    r"AS updated_at FROM state_records WHERE state = %s "
    r"AND \(target_kind, target_name, subject_kind, subject_key\) > \(%s, %s, %s, %s\) "
    r"ORDER BY target_kind, target_name, subject_kind, subject_key LIMIT %s$"
)
def _list_records_all(cur, pg, norm, params):
    state, t0, t1, t2, t3, limit = params
    cur._all = _record_page(pg, state, (t0, t1, t2, t3), limit)


@_on(
    r"SELECT target_kind, target_name, subject_kind, subject_key, data, extract\(epoch FROM updated_at\)::float8 "
    r"AS updated_at FROM state_records WHERE state = %s "
    r"AND \(target_kind, target_name, subject_kind, subject_key\) > \(%s, %s, %s, %s\) "
    r"AND subject_kind = %s ORDER BY target_kind, target_name, subject_kind, subject_key LIMIT %s$"
)
def _list_records_kind(cur, pg, norm, params):
    state, t0, t1, t2, t3, kind, limit = params
    cur._all = _record_page(pg, state, (t0, t1, t2, t3), limit, kind=kind)


# -- writes page -------------------------------------------------------------
_WRITES_PAGE = (
    "WITH names AS (SELECT %(kind)s::text AS subject_kind, %(key)s::text AS subject_key "
    "UNION SELECT alias_kind, alias_key FROM state_subject_aliases "
    "WHERE state = %(state)s AND target_kind = %(tk)s AND target_name = %(tn)s "
    "AND canonical_kind = %(kind)s AND canonical_key = %(key)s) "
    "SELECT w.id, w.seq, w.at, w.door, w.actor, w.consumer, w.meta, w.run_id, w.turn_id, w.inbound_id, "
    "w.paths, w.op_id FROM names CROSS JOIN LATERAL (SELECT * FROM state_writes "
    "WHERE state = %(state)s AND target_kind = %(tk)s AND target_name = %(tn)s "
    "AND subject_kind = names.subject_kind AND subject_key = names.subject_key "
)
_WRITES_PAGE_ORDER = "ORDER BY id DESC LIMIT %(limit)s) AS w ORDER BY w.id DESC LIMIT %(limit)s"
_WRITE_COLS = (
    "id",
    "seq",
    "at",
    "door",
    "actor",
    "consumer",
    "meta",
    "run_id",
    "turn_id",
    "inbound_id",
    "paths",
    "op_id",
)


@_on(rf"^{re.escape(_WRITES_PAGE)}(AND id < %\(before\)s )?{re.escape(_WRITES_PAGE_ORDER)}$")
def _writes_page(cur, pg, norm, params):
    scope = (params["state"], params["tk"], params["tn"])
    survivor = (params["kind"], params["key"])
    names = {survivor} | {
        key[3:]
        for key, row in pg.aliases.items()
        if key[:3] == scope and (row["canonical_kind"], row["canonical_key"]) == survivor
    }
    rows = [
        w
        for w in pg.writes
        if (w["state"], w["target_kind"], w["target_name"]) == scope
        and (w["subject_kind"], w["subject_key"]) in names
        and ("AND id <" not in norm or w["id"] < params["before"])
    ]
    rows.sort(key=lambda w: w["id"], reverse=True)
    cur._all = [{col: w[col] for col in _WRITE_COLS} for w in rows[: params["limit"]]]


# -- retention sweep ---------------------------------------------------------
@_on(
    r"DELETE FROM state_records r USING state_declarations d WHERE r.state = d.name "  # noqa: S608 a fake-store match pattern, never executed
    r"AND COALESCE\(d.retention_days, %\(default\)s\) IS NOT NULL "
    r"AND now\(\) - r.updated_at > make_interval\(days => COALESCE\(d.retention_days, %\(default\)s\)\) "
    r"AND NOT EXISTS \(SELECT 1 FROM state_outbox CROSS JOIN LATERAL unnest\(record_keys\) AS written "
    rf"WHERE {re.escape(UNAPPLIED)} "
    r"AND written::jsonb = jsonb_build_array\(r.state, r.target_kind, r.target_name, r.subject_kind, r.subject_key\)\) "
    r"RETURNING r.state$"
)
def _prune_expired(cur, pg, norm, params):
    default = params["default"]
    kept = {tuple(json.loads(key)) for row in pg.outbox.values() if _unapplied(row) for key in row["record_keys"]}
    now = pg.now()
    victims = []
    for rkey, rec in pg.records.items():
        decl = pg.declarations.get(rec["state"])
        if decl is None or rkey in kept:
            continue
        eff = decl["retention_days"] if decl["retention_days"] is not None else default
        if eff is None:
            continue
        if _older_than(now, rec["updated_at"], eff):
            victims.append(rkey)
    for rkey in victims:
        state = pg.records[rkey]["state"]
        del pg.records[rkey]
        cur._all.append({"state": state})


# -- the pending-save outbox -------------------------------------------------
def _exact(sql: str):
    """Register a handler for one statement, matched exactly after whitespace normalisation."""
    return _on("^" + re.escape(" ".join(sql.split())) + "$")


def _unapplied(row: dict[str, Any]) -> bool:
    return row["status"] in ("awaiting_outcome", "pending") or (
        row["status"] == "failed" and row["records_applied_at"] is None
    )


def _outstanding(row: dict[str, Any]) -> bool:
    return row["status"] in ("awaiting_outcome", "pending", "calls", "running", "failed")


def _held(row: dict[str, Any]) -> bool:
    return row["status"] in ("awaiting_outcome", "parked")


def _held_for(row: dict[str, Any], turn: str | None) -> bool:
    """Whether ``row`` awaits ``turn``'s own reply: it holds nothing up inside that turn."""
    return row["status"] == "awaiting_outcome" and turn is not None and row["turn_id"] == turn


def _turn_of(pg, row_id: int) -> str | None:
    row = pg.outbox.get(row_id)
    return None if row is None else row["turn_id"]


def _overlaps(row_keys: list[str], keys: list[str]) -> bool:
    return not set(row_keys).isdisjoint(keys)


@_exact(
    "SELECT a.canonical_kind, a.canonical_key, EXISTS (SELECT 1 FROM state_outbox "  # noqa: S608 a fake-store match pattern, never executed
    f"WHERE record_keys && %(keys)s::text[] AND {unapplied_for('%(turn)s::text')}) AS outbox_pending "
    "FROM (SELECT 1) AS one LEFT JOIN state_subject_aliases a "
    "ON a.state = %(state)s AND a.target_kind = %(tk)s AND a.target_name = %(tn)s "
    "AND a.alias_kind = %(kind)s AND a.alias_key = %(key)s"
)
def _resolve_alias_checked(cur, pg, norm, params):
    row = pg.aliases.get((params["state"], params["tk"], params["tn"], params["kind"], params["key"]))
    pending = any(
        _unapplied(o) and not _held_for(o, params["turn"]) and _overlaps(o["record_keys"], params["keys"])
        for o in pg.outbox.values()
    )
    cur._one = {
        "canonical_kind": None if row is None else row["canonical_kind"],
        "canonical_key": None if row is None else row["canonical_key"],
        "outbox_pending": pending,
    }


@_exact(
    "SELECT canonical_kind AS kind, canonical_key AS key FROM state_subject_aliases "
    "WHERE target_kind = %(tk)s AND target_name = %(tn)s AND alias_kind = %(kind)s AND alias_key = %(key)s "
    "UNION SELECT a.alias_kind, a.alias_key FROM state_subject_aliases a "
    "WHERE a.target_kind = %(tk)s AND a.target_name = %(tn)s "
    "AND ((a.canonical_kind = %(kind)s AND a.canonical_key = %(key)s) "
    "OR EXISTS (SELECT 1 FROM state_subject_aliases b WHERE b.state = a.state "
    "AND b.target_kind = a.target_kind AND b.target_name = a.target_name "
    "AND b.alias_kind = %(kind)s AND b.alias_key = %(key)s "
    "AND b.canonical_kind = a.canonical_kind AND b.canonical_key = a.canonical_key))"
)
def _subjects_cleared_with(cur, pg, norm, params):
    tk, tn, kind, key = params["tk"], params["tn"], params["kind"], params["key"]
    in_target = [a for a in pg.aliases.values() if a["target_kind"] == tk and a["target_name"] == tn]
    canonicals = {
        (a["state"], a["canonical_kind"], a["canonical_key"])
        for a in in_target
        if (a["alias_kind"], a["alias_key"]) == (kind, key)
    }
    named = {(ck, ckey) for _state, ck, ckey in canonicals}
    named |= {
        (a["alias_kind"], a["alias_key"])
        for a in in_target
        if (a["canonical_kind"], a["canonical_key"]) == (kind, key)
        or (a["state"], a["canonical_kind"], a["canonical_key"]) in canonicals
    }
    cur._all = [{"kind": k, "key": v} for k, v in sorted(named)]


def _insert_outbox(pg, params, *, status: str):
    record_keys, subject_keys, targets, states, run_id, trace_id, parent_span_id, records, subjects, calls, turn_id = (
        params
    )
    row_id = pg.next_outbox_id()
    pg.outbox[row_id] = {
        "id": row_id,
        "status": status,
        "record_keys": list(record_keys),
        "subject_keys": list(subject_keys),
        "targets": list(targets),
        "states": list(states),
        "run_id": run_id,
        "trace_id": trace_id,
        "parent_span_id": parent_span_id,
        "records": _unwrap(records),
        "subjects": _unwrap(subjects),
        "calls": _unwrap(calls),
        "calls_done": 0,
        "attempts": 0,
        "next_attempt_at": None,
        "claimed_by": None,
        "lease_until": None,
        "last_error": None,
        "failed_phase": None,
        "created_at": pg.now(),
        "applicable_at": pg.now(),
        "records_applied_at": None if status == "pending" else pg.now(),
        "failed_at": None,
        "turn_id": turn_id,
        "landed_status": None,
    }
    return row_id


@_exact(
    "INSERT INTO state_outbox (status, records_applied_at, applicable_at, record_keys, subject_keys, "
    "targets, states, run_id, trace_id, parent_span_id, records, subjects, calls, turn_id) "
    "VALUES ('pending', NULL, clock_timestamp(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "RETURNING id"
)
def _insert_outbox_pending(cur, pg, norm, params):
    cur._one = {"id": _insert_outbox(pg, params, status="pending")}


@_exact(
    "INSERT INTO state_outbox (status, records_applied_at, applicable_at, record_keys, subject_keys, "
    "targets, states, run_id, trace_id, parent_span_id, records, subjects, calls, turn_id) "
    "VALUES ('calls', clock_timestamp(), clock_timestamp(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "RETURNING id"
)
def _insert_outbox_calls(cur, pg, norm, params):
    cur._one = {"id": _insert_outbox(pg, params, status="calls")}


@_on(r"^INSERT INTO state_outbox \(status, turn_id, .* VALUES \('awaiting_outcome', .* RETURNING id$")
def _insert_outbox_awaiting(cur, pg, norm, params):
    turn_id, record_keys, subject_keys, targets, states, run_id, trace_id, parent_span_id, records, calls = params
    row_id = _insert_outbox(
        pg,
        (record_keys, subject_keys, targets, states, run_id, trace_id, parent_span_id, records, [], calls, turn_id),
        status="awaiting_outcome",
    )
    pg.outbox[row_id].update(applicable_at=None, records_applied_at=None)
    cur._one = {"id": row_id}


@_on(
    r"^SELECT id, status, .* FROM state_outbox WHERE turn_id = %s AND "  # noqa: S608 a fake-store match pattern, never executed
    + re.escape(HELD)
    + r" ORDER BY id FOR UPDATE$"
)
def _outbox_lock_held(cur, pg, norm, params):
    (turn_id,) = params
    cur._all = [dict(o) for _i, o in sorted(pg.outbox.items()) if o["turn_id"] == turn_id and _held(o)]


@_on(
    r"^UPDATE state_outbox SET status = 'pending', applicable_at = clock_timestamp\(\), landed_status = %s, "
    r"records = %s, calls = %s WHERE id = %s .*$"
)
def _outbox_mark_released_pending(cur, pg, norm, params):
    landed_status, records, calls, row_id = params
    pg.outbox[row_id].update(
        status="pending",
        applicable_at=pg.now(),
        landed_status=landed_status,
        records=_unwrap(records),
        calls=_unwrap(calls),
    )


@_on(
    r"^UPDATE state_outbox SET status = 'calls', records_applied_at = clock_timestamp\(\), "
    r"applicable_at = clock_timestamp\(\), landed_status = %s, records = %s, calls = %s WHERE id = %s .*$"
)
def _outbox_mark_released_calls(cur, pg, norm, params):
    landed_status, records, calls, row_id = params
    pg.outbox[row_id].update(
        status="calls",
        records_applied_at=pg.now(),
        applicable_at=pg.now(),
        landed_status=landed_status,
        records=_unwrap(records),
        calls=_unwrap(calls),
    )


@_exact(f"DELETE FROM state_outbox WHERE turn_id = %s AND {HELD}")  # noqa: S608 a fake-store match pattern, never executed
def _outbox_finish_unmade(cur, pg, norm, params):
    (turn_id,) = params
    gone = [i for i, o in pg.outbox.items() if o["turn_id"] == turn_id and _held(o)]
    for i in gone:
        del pg.outbox[i]
    cur.rowcount = len(gone)


@_exact("UPDATE state_outbox SET status = 'parked' WHERE turn_id = %s AND status = 'awaiting_outcome'")
def _outbox_park(cur, pg, norm, params):
    (turn_id,) = params
    parked = [o for o in pg.outbox.values() if o["turn_id"] == turn_id and o["status"] == "awaiting_outcome"]
    for o in parked:
        o["status"] = "parked"
    cur.rowcount = len(parked)


@_exact(
    "UPDATE state_outbox SET turn_id = %s, status = 'parked', "  # noqa: S608 a fake-store match pattern, never executed
    "subject_keys = ARRAY(SELECT DISTINCT k FROM unnest(subject_keys || %s::text[]) AS k) "
    f"WHERE turn_id = %s AND {HELD}"
)
def _outbox_rekey(cur, pg, norm, params):
    to_turn, subject_keys, from_turn = params
    moved = [o for o in pg.outbox.values() if o["turn_id"] == from_turn and _held(o)]
    for o in moved:
        o.update(turn_id=to_turn, status="parked", subject_keys=sorted(set(o["subject_keys"]) | set(subject_keys)))
    cur.rowcount = len(moved)


@_on(r"^DELETE FROM state_outbox WHERE turn_id = %s AND status = 'parked' RETURNING id, status, .*$")
def _outbox_take_parked(cur, pg, norm, params):
    (turn_id,) = params
    taken = [i for i, o in sorted(pg.outbox.items()) if o["turn_id"] == turn_id and o["status"] == "parked"]
    cur._all = [dict(pg.outbox.pop(i)) for i in taken]


@_on(r"^SELECT id, status, .* FROM state_outbox WHERE states @> ARRAY\[%s\]::text\[\] ORDER BY id FOR UPDATE$")
def _outbox_rows_of_state(cur, pg, norm, params):
    (name,) = params
    cur._all = [dict(o) for _i, o in sorted(pg.outbox.items()) if name in o["states"]]


@_exact("UPDATE state_outbox SET states = %s, records = %s, subjects = %s, record_keys = %s WHERE id = %s")
def _outbox_rewrite_states(cur, pg, norm, params):
    states, records, subjects, record_keys, row_id = params
    pg.outbox[row_id].update(
        states=states, records=_unwrap(records), subjects=_unwrap(subjects), record_keys=record_keys
    )


@_exact(
    "DELETE FROM state_outbox WHERE id = ANY(%s) AND states = '{}' "
    "AND (status = 'failed' OR records_applied_at IS NULL)"
)
def _outbox_delete_stateless(cur, pg, norm, params):
    (ids,) = params
    pg.outbox = {
        i: o
        for i, o in pg.outbox.items()
        if i not in ids or o["states"] or (o["status"] != "failed" and o["records_applied_at"] is not None)
    }


@_exact("SELECT record_keys FROM state_outbox WHERE id = %s")
def _outbox_record_keys(cur, pg, norm, params):
    row = pg.outbox.get(params[0])
    cur._one = None if row is None else {"record_keys": list(row["record_keys"])}


@_exact("SELECT status, claimed_by FROM state_outbox WHERE id = %s")
def _outbox_status(cur, pg, norm, params):
    row = pg.outbox.get(params[0])
    cur._one = None if row is None else {"status": row["status"], "claimed_by": row["claimed_by"]}


@_exact("SELECT set_config('lock_timeout', %s, true)")
def _set_lock_timeout(cur, pg, norm, params):
    pg.lock_timeouts.append(params[0])


@_exact("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))")
def _advisory_lock(cur, pg, norm, params):
    pg.advisory_locks.append(params[0])


@_exact("SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))")
def _shared_advisory_lock(cur, pg, norm, params):
    pg.shared_advisory_locks.append(params[0])


@_exact(
    "SELECT id, status FROM state_outbox WHERE id < %s AND record_keys && %s::text[] "  # noqa: S608 a fake-store match pattern, never executed
    f"AND {unapplied_for('(SELECT turn_id FROM state_outbox WHERE id = %s)')} ORDER BY id LIMIT 1"
)
def _outbox_older_unapplied(cur, pg, norm, params):
    row_id, keys, _row_id = params
    turn = _turn_of(pg, row_id)
    older = [
        o
        for i, o in sorted(pg.outbox.items())
        if i < row_id and _unapplied(o) and not _held_for(o, turn) and _overlaps(o["record_keys"], keys)
    ]
    cur._one = None if not older else {"id": older[0]["id"], "status": older[0]["status"]}


def _retry_in(pg, row: dict[str, Any]) -> float | None:
    """The seconds until ``row``'s next attempt, as the store reads them on the database's clock."""
    due = row["next_attempt_at"]
    return None if due is None else (due - pg.now()).total_seconds()


@_on(r"^SELECT id, status, record_keys, .* AS retry_in FROM state_outbox WHERE id = %s( FOR UPDATE)?$")
def _outbox_row_and_due(cur, pg, norm, params):
    row = pg.outbox.get(params[0])
    cur._one = None if row is None else {**row, "due": (_retry_in(pg, row) or 0) <= 0, "retry_in": _retry_in(pg, row)}


@_on(r"^SELECT id, status, record_keys, .* FROM state_outbox WHERE id = %s$")
def _outbox_row_by_id(cur, pg, norm, params):
    row = pg.outbox.get(params[0])
    cur._one = None if row is None else dict(row)


@_exact(
    "UPDATE state_outbox SET status = 'calls', records_applied_at = clock_timestamp(), attempts = 0, "
    "next_attempt_at = NULL, last_error = NULL WHERE id = %s"
)
def _outbox_to_calls(cur, pg, norm, params):
    row = pg.outbox[params[0]]
    row.update(status="calls", records_applied_at=pg.now(), attempts=0, next_attempt_at=None, last_error=None)
    cur.rowcount = 1


@_exact("DELETE FROM state_outbox WHERE id = %s")
def _outbox_delete(cur, pg, norm, params):
    cur.rowcount = int(pg.outbox.pop(params[0], None) is not None)


@_on(
    r"^UPDATE state_outbox SET attempts = attempts \+ %\(inc\)s, last_error = %\(error\)s, "  # noqa: S608 a fake-store match pattern, never executed
    rf".* WHERE id = %\(id\)s AND (status = 'pending' AND {re.escape(DUE)}"
    r"|status = 'running' AND claimed_by = %\(claim\)s) "
    r"RETURNING status, attempts, extract\(epoch FROM next_attempt_at - clock_timestamp\(\)\)::float8 AS retry_in$"
)
def _outbox_record_failure(cur, pg, norm, params):
    row = pg.outbox.get(params["id"])
    if row is None:
        return
    if params["phase"] == "records":
        if row["status"] != "pending" or (_retry_in(pg, row) or 0) > 0:
            return
    elif row["status"] != "running" or row["claimed_by"] != params["claim"]:
        return
    attempts = row["attempts"] + params["inc"]
    retry = params["retryable"] and attempts < params["max"]
    row.update(
        attempts=attempts,
        last_error=params["error"],
        status=params["retry"] if retry else "failed",
        next_attempt_at=pg.now() if retry else None,
        failed_phase=None if retry else params["phase"],
        failed_at=None if retry else pg.now(),
        claimed_by=None,
        lease_until=None,
    )
    cur._one = {"status": row["status"], "attempts": attempts, "retry_in": _retry_in(pg, row)}


@_exact(
    "SELECT EXISTS (SELECT 1 FROM state_outbox WHERE record_keys && %s::text[] "  # noqa: S608 a fake-store match pattern, never executed
    f"AND {unapplied_for('%s::text')}) AS pending"
)
def _outbox_check_records(cur, pg, norm, params):
    keys, turn = params
    cur._one = {
        "pending": any(
            _unapplied(o) and not _held_for(o, turn) and _overlaps(o["record_keys"], keys) for o in pg.outbox.values()
        )
    }


@_exact(f"SELECT EXISTS (SELECT 1 FROM state_outbox WHERE record_keys && %s::text[] AND {UNAPPLIED}) AS pending")  # noqa: S608 a fake-store match pattern, never executed
def _outbox_fold_recheck(cur, pg, norm, params):
    (keys,) = params
    cur._one = {"pending": any(_unapplied(o) and _overlaps(o["record_keys"], keys) for o in pg.outbox.values())}


@_exact(
    "SELECT id, status FROM state_outbox WHERE record_keys && %s::text[] "  # noqa: S608 a fake-store match pattern, never executed
    f"AND {unapplied_for('%s::text')} ORDER BY id"
)
def _outbox_unapplied_on_records(cur, pg, norm, params):
    keys, turn = params
    cur._all = [
        {"id": o["id"], "status": o["status"]}
        for _i, o in sorted(pg.outbox.items())
        if _unapplied(o) and not _held_for(o, turn) and _overlaps(o["record_keys"], keys)
    ]


@_exact(
    "SELECT id, status, record_keys, subject_keys, targets, states, run_id, trace_id, parent_span_id, records, "  # noqa: S608 a fake-store match pattern, never executed
    "subjects, calls, calls_done, attempts, next_attempt_at, claimed_by, lease_until, last_error, failed_phase, "
    "created_at, applicable_at, records_applied_at, failed_at, turn_id, landed_status FROM state_outbox "
    "WHERE states @> ARRAY[%s]::text[] "
    f"AND {unapplied_for('%s::text')} ORDER BY id"
)
def _outbox_unapplied_on_state(cur, pg, norm, params):
    state, turn = params
    cur._all = [
        dict(o)
        for _i, o in sorted(pg.outbox.items())
        if _unapplied(o) and not _held_for(o, turn) and state in o["states"]
    ]


@_exact(f"SELECT id, subjects FROM state_outbox WHERE states @> ARRAY[%s]::text[] AND {UNAPPLIED} ORDER BY id")  # noqa: S608 a fake-store match pattern, never executed
def _held_saves_on_state(cur, pg, norm, params):
    (state,) = params
    cur._all = [
        {"id": o["id"], "subjects": o["subjects"]}
        for _i, o in sorted(pg.outbox.items())
        if _unapplied(o) and state in o["states"]
    ]


@_exact(
    "SELECT id, status, subject_keys FROM state_outbox WHERE subject_keys && %s::text[] "  # noqa: S608 a fake-store match pattern, never executed
    f"AND {outstanding_for('%s::text')} ORDER BY id"
)
def _outbox_outstanding_on_subjects(cur, pg, norm, params):
    keys, turn = params
    cur._all = [
        {"id": o["id"], "status": o["status"], "subject_keys": list(o["subject_keys"])}
        for _i, o in sorted(pg.outbox.items())
        if _outstanding(o) and not _held_for(o, turn) and _overlaps(o["subject_keys"], keys)
    ]


@_exact(
    "SELECT id, status, subject_keys FROM state_outbox WHERE subject_keys && %s::text[] "  # noqa: S608 a fake-store match pattern, never executed
    f"AND ({outstanding_for('%s::text')} OR {status_in('parked')}) ORDER BY id"
)
def _outbox_outstanding_or_parked_on_subjects(cur, pg, norm, params):
    keys, turn = params
    cur._all = [
        {"id": o["id"], "status": o["status"], "subject_keys": list(o["subject_keys"])}
        for _i, o in sorted(pg.outbox.items())
        if ((_outstanding(o) and not _held_for(o, turn)) or o["status"] == "parked")
        and _overlaps(o["subject_keys"], keys)
    ]


@_exact(
    "SELECT id, status, subject_keys, targets FROM state_outbox WHERE targets && %s::text[] "  # noqa: S608 a fake-store match pattern, never executed
    f"AND ({outstanding_for('%s::text')} OR {status_in('parked')}) ORDER BY id"
)
def _outbox_outstanding_on_targets(cur, pg, norm, params):
    targets, turn = params
    cur._all = [
        {"id": o["id"], "status": o["status"], "subject_keys": list(o["subject_keys"]), "targets": list(o["targets"])}
        for _i, o in sorted(pg.outbox.items())
        if ((_outstanding(o) and not _held_for(o, turn)) or o["status"] == "parked")
        and _overlaps(o["targets"], targets)
    ]


@_exact(
    "SELECT DISTINCT id, status, call ->> 'target' AS tool FROM state_outbox "
    "CROSS JOIN LATERAL json_array_elements(calls) WITH ORDINALITY AS deferred (call, place) "
    "WHERE place > calls_done AND call ->> 'kind' = 'tool' AND call ->> 'target' = ANY(%s::text[]) "
    "ORDER BY id, tool"
)
def _outbox_calls_waiting_on(cur, pg, norm, params):
    (tools,) = params
    cur._all = [
        {"id": o["id"], "status": o["status"], "tool": tool}
        for _i, o in sorted(pg.outbox.items())
        for tool in sorted(
            {call["target"] for call in o["calls"][o["calls_done"] :] if call["kind"] == "tool"} & set(tools)
        )
    ]


@_exact(
    "SELECT id, status, subject_keys FROM state_outbox WHERE id < %s AND subject_keys && %s::text[] "  # noqa: S608 a fake-store match pattern, never executed
    f"AND {outstanding_for('(SELECT turn_id FROM state_outbox WHERE id = %s)')} ORDER BY id LIMIT 1"
)
def _outbox_blocker(cur, pg, norm, params):
    row_id, keys, _row_id = params
    turn = _turn_of(pg, row_id)
    older = [
        o
        for i, o in sorted(pg.outbox.items())
        if i < row_id and _outstanding(o) and not _held_for(o, turn) and _overlaps(o["subject_keys"], keys)
    ]
    cur._one = (
        None
        if not older
        else {"id": older[0]["id"], "status": older[0]["status"], "subject_keys": older[0]["subject_keys"]}
    )


@_exact(f"SELECT DISTINCT unnest(states) AS state FROM state_outbox WHERE {unapplied_for('%s::text')} ORDER BY state")  # noqa: S608 a fake-store match pattern, never executed
def _outbox_unapplied_states(cur, pg, norm, params):
    (turn,) = params
    cur._all = [
        {"state": s}
        for s in sorted(
            {st for o in pg.outbox.values() if _unapplied(o) and not _held_for(o, turn) for st in o["states"]}
        )
    ]


def serve_fake_states_pg(monkeypatch: pytest.MonkeyPatch) -> FakeStatesPg:
    """Serve the states store from a fresh in-memory Postgres through its pooled ``client_ctx``; the Postgres counts
    the jq library's evictions."""
    fake = FakeStatesPg()
    serve_fake_postgres(monkeypatch, store_module, _FakePool(fake))
    monkeypatch.setattr(evictions_module, "evict_library", fake.evict_library)
    return fake


def serve_empty_states_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve the states store from an empty in-memory Postgres through its ``client_ctx``, and nothing else."""
    monkeypatch.setattr(store_module, "client_ctx", client_ctx_yielding(_FakePool(FakeStatesPg())))


def serve_states_store_to_any_client(monkeypatch: pytest.MonkeyPatch, fake: FakeStatesPg) -> None:
    """Serve the states store from ``fake`` through its ``client_ctx`` for whatever client class it opens. The store
    resolves its bound database through the registry, so the default database is turned on."""
    turn_default_database_on(monkeypatch)
    monkeypatch.setattr(store_module, "client_ctx", client_ctx_yielding(_FakePool(fake)))


@pytest.fixture
def catalog(store: PostgresStatesStore) -> CatalogSnapshot:
    """The version-keyed entry source a store write path validates and applies with."""
    return CatalogSnapshot(store)


@pytest.fixture
def store() -> PostgresStatesStore:
    return PostgresStatesStore()


@pytest.fixture
def svc(monkeypatch: pytest.MonkeyPatch, acting_deployment: None) -> Iterator[StatesService]:
    """A states service over the in-memory fake store, the store configured and a fake app bound for
    the service's lifetime: the attach-check evaluation and the by-id save compile render through
    the bound resource manager."""
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    with tai42_app.bound(_FakeApp()):
        yield StatesService(store=FakeStatesStore())  # type: ignore[arg-type]


@pytest.fixture
def check_resources_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake store's check resources served by the app's storage provider as held stored files, so a
    by-id body naming one renders."""
    install_held_stored_files(monkeypatch, InMemoryTextStorage.sharing(_CHECK_RESOURCES))


@pytest.fixture(autouse=True)
def _one_principal_and_no_library(ownership_gate_off: None, empty_jq_library: None) -> None:
    """The deployment's own principal owns every record, and no program calls a library function."""


@pytest.fixture(autouse=True)
def _library_evictions_land(library_evictions_land: None) -> None:
    """Every test here writes attachments with no worker bus."""


@pytest.fixture
def pg_svc(
    states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch, acting_deployment: None
) -> Iterator[StatesService]:
    """A states service over the real store on the fake Postgres, a fake app bound for its lifetime."""
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    with tai42_app.bound(_FakeApp()):
        yield StatesService(store=PostgresStatesStore())


@pytest.fixture
def states_fake_app_bound() -> Iterator[None]:
    """The fake app bound for the test, so a program body renders through
    ``tai42_app.storage.resource_manager`` (inline ``content`` verbatim) without the full app."""
    with tai42_app.bound(_FakeApp()):
        yield


# A real-Postgres states test's fixtures.
REAL_POSTGRES_FIXTURES = pytest.mark.usefixtures("states_fake_app_bound", "door_context")


@pytest.fixture
def unbound_svc(monkeypatch: pytest.MonkeyPatch, acting_deployment: None) -> StatesService:
    """A states service over the in-memory fake store, the store configured and no app bound."""
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    return StatesService(store=FakeStatesStore())  # type: ignore[arg-type]


class ProbeKind:
    """A neutral deferred-call kind: captures its arguments; every apply is recorded, optionally gated.

    ``levels`` holds the retry level of each capture."""

    def __init__(self) -> None:
        self.applied: list[tuple[dict[str, Any], str]] = []
        self.gate: Any = None
        self.raises: BaseException | None = None
        self.levels: list[RetryLevel] = []

    async def capture(self, target: str, arguments: dict[str, Any], *, retry: RetryLevel) -> dict[str, Any]:
        self.levels.append(retry)
        return {"target": target, "arguments": arguments}

    async def apply(self, payload: dict[str, Any], *, idempotency_key: str) -> None:
        self.applied.append((payload, idempotency_key))
        if self.gate is not None:
            await park_until(self.gate)
        if self.raises is not None:
            raise self.raises


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> ProbeKind:
    kind = ProbeKind()
    monkeypatch.setattr(calls_mod, "_kinds", {})
    calls_mod.register_deferred_call_kind("tool", kind)
    return kind
