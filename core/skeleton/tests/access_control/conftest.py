"""Fakes for the access_control feature.

Two stand-ins, no real backends:

* :class:`FakeRedis` — an in-memory plain Redis of string and hash keys, installed by
  :func:`install_access_control_redis`.
* :class:`FakeAccessControlPg` — a stateful in-memory Postgres modelling the
  ``access_control_policies``, ``access_control_routes`` and
  ``access_control_principals`` tables: it interprets the store's SQL by normalized
  prefix, snapshots/restores the tables on a transaction rollback, enforces the
  ``UNIQUE`` constraints, and takes an injectable ``fault``. It answers the statements that settle
  an owned record's cut transfers from the rows :meth:`FakeAccessControlPg.add_cut_transfer` seeds,
  no principal's end on record, and the delete of an owner's own media conversions. Where
  it is installed: :func:`install_access_control_pg`.
"""

from __future__ import annotations

import asyncio
import copy
import fnmatch
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from psycopg.errors import UniqueViolation
from redis.exceptions import WatchError
from tai42_contract.access_control.identity import ApiKeyIdentityProvider
from tai42_kit.clients.impl.postgres import Json, PostgresClient, read_connection
from tai42_kit.clients.testing import client_ctx_by_class, client_ctx_yielding
from tai42_kit.settings import reset_all_settings

from .._deployment_settings import turn_default_database_on
from .._fakes.access_control_gate import set_access_control
from .._fakes.memory_storage import InMemoryTextStorage
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import HeldStoredFiles, install_held_stored_files
from .._fakes.template_renderer import FakeTemplateRenderer
from .._identity_provider import install_sole_identity_provider
from ..db.statement_text import Query, statement_text


@pytest.fixture(autouse=True)
def _access_control_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control on for every test here; a test of the gate-off path turns it off itself."""
    set_access_control(monkeypatch, enable=True)


@pytest.fixture(autouse=True)
def _default_database(monkeypatch: pytest.MonkeyPatch) -> None:
    turn_default_database_on(monkeypatch)


@pytest.fixture(autouse=True)
def _no_sandbox_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """No sandbox provider registered: a principal's removal finds no command sandbox to end."""
    monkeypatch.setattr(
        "tai42_skeleton.connectors.command_server.person_sessions.tai42_app",
        SimpleNamespace(sandboxes=SimpleNamespace(sandbox=None)),
    )


class FakeRedis:
    """An in-memory plain Redis of string and hash keys. Expiry applies to string keys only, on a fake clock
    that only :meth:`advance` moves."""

    def __init__(
        self,
        *,
        strings: dict | None = None,
        hashes: dict | None = None,
        raise_get: Exception | None = None,
        raise_hgetall: Exception | None = None,
    ) -> None:
        self._strings = strings or {}
        self._hashes = hashes or {}
        self._raise_get = raise_get
        self._raise_hgetall = raise_hgetall

        # A per-key deadline against a test-driven clock (``advance`` moves it forward),
        # so ``EX`` is honored deterministically without wall-clock sleeps.
        self._expiry: dict[str, float] = {}
        self._now: float = 0.0

        # Optimistic-lock bookkeeping for the WATCH/MULTI pipeline below. Every
        # write bumps a global revision and stamps it on the touched key; a
        # ``watch`` snapshots those stamps and ``execute`` aborts (WatchError) when
        # a watched key's stamp moved.
        self._rev = 0
        self._key_rev: dict[str, int] = {}

    def policy_version(self) -> int:
        """The ``ac:policy_version`` counter as the bumps left it, ``0`` before the first."""
        return int(self._strings.get("ac:policy_version", "0"))

    def _touch(self, key: str) -> None:
        self._rev += 1
        self._key_rev[key] = self._rev

    def advance(self, seconds: float) -> None:
        """Move the fake clock forward, so a key past its ``EX`` deadline reads as
        expired."""
        self._now += seconds

    def _purge_if_expired(self, key: str) -> None:
        deadline = self._expiry.get(key)
        if deadline is not None and self._now >= deadline:
            self._strings.pop(key, None)
            self._expiry.pop(key, None)

    def pipeline(self, transaction: bool = True, shard_hint: str | None = None) -> _FakePipeline:
        return _FakePipeline(self)

    async def get(self, key):
        if self._raise_get is not None:
            raise self._raise_get
        self._purge_if_expired(key)
        value = self._strings.get(key)
        # A real network round-trip suspends after the read; yield here so two concurrent
        # callers doing a non-atomic read-then-write (``get`` then ``delete``) BOTH
        # complete their read before either deletes — modelling the check-then-act race.
        # ``getdel`` deliberately does NOT yield (it is one atomic step), so an atomic
        # single-use burn still admits exactly one winner.
        await asyncio.sleep(0)
        return value

    async def getdel(self, key):
        """Atomic read-and-delete: returns the value and removes the key, or ``None``
        when absent/expired."""
        self._purge_if_expired(key)
        value = self._strings.pop(key, None)
        if value is not None:
            self._expiry.pop(key, None)
            self._touch(key)
        return value

    async def hgetall(self, key):
        if self._raise_hgetall is not None:
            raise self._raise_hgetall
        return dict(self._hashes.get(key, {}))

    # -- write / scan surface ------------------------------------------------

    async def set(self, key, value, *, ex=None, nx=False):
        # ``nx``: only write when the key is absent, returning
        # ``None`` on a collision as redis does. ``ex``: an expiry in seconds against the
        # fake clock.
        self._purge_if_expired(key)
        if nx and key in self._strings:
            return None
        self._strings[key] = str(value)
        if ex is not None:
            self._expiry[key] = self._now + ex
        else:
            self._expiry.pop(key, None)
        self._touch(key)
        return True

    async def incr(self, key):
        value = int(self._strings.get(key, "0")) + 1
        self._strings[key] = str(value)
        self._touch(key)
        return value

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            present = any(key in store for store in (self._strings, self._hashes))
            self._strings.pop(key, None)
            self._hashes.pop(key, None)
            self._expiry.pop(key, None)
            # Redis marks a key modified (invalidating a WATCH) only when DEL
            # actually removes something; a DEL of an absent key dirties nothing.
            if present:
                removed += 1
                self._touch(key)
        return removed

    async def hset(self, key, mapping):
        existing = self._hashes.setdefault(key, {})
        stored = {field: str(value) for field, value in mapping.items()}
        new_fields = sum(1 for field in stored if field not in existing)
        existing.update(stored)
        self._touch(key)
        return new_fields

    async def scan_iter(self, match):
        # Redis SCAN matches keys across every value type with GLOB semantics, so
        # ``fnmatch`` is the faithful stand-in: a metacharacter mid-``match`` (``*``,
        # ``?``, ``[``) matches exactly as redis would, not merely as a prefix.
        seen: set[str] = set()
        for store in (self._strings, self._hashes):
            for key in list(store):
                if key not in seen and fnmatch.fnmatchcase(key, match):
                    seen.add(key)
                    yield key


class _FakePipeline:
    """A faithful in-memory stand-in for a redis-py async WATCH/MULTI pipeline.

    Before ``multi()`` the pipeline is in immediate mode: read commands hit the
    store now and return a value. ``multi()`` opens the transactional block, after
    which write commands are QUEUED (returning the pipeline) and applied together
    only on ``execute()``. ``execute`` aborts with ``WatchError`` if a watched key's
    revision moved since it was watched; otherwise it applies the queue in order
    and returns each command's result. Every path resets the pipeline so the same
    object is reusable across optimistic-lock retries, exactly as redis-py does.
    """

    def __init__(self, fake: FakeRedis) -> None:
        self._fake = fake
        self._watched: dict[str, int] = {}
        self._in_multi = False
        self._queue: list[tuple[str, tuple]] = []

    async def __aenter__(self) -> _FakePipeline:
        return self

    async def __aexit__(self, *exc) -> bool:
        await self.reset()
        return False

    async def reset(self) -> None:
        self._watched = {}
        self._in_multi = False
        self._queue = []

    async def watch(self, *names: str) -> bool:
        if self._in_multi:
            raise RuntimeError("Cannot issue a WATCH after a MULTI")
        for name in names:
            self._watched[name] = self._fake._key_rev.get(name, 0)
        return True

    def multi(self) -> None:
        self._in_multi = True

    # -- immediate reads (before MULTI) --------------------------------------

    async def get(self, key):
        return await self._fake.get(key)

    async def hgetall(self, key):
        return await self._fake.hgetall(key)

    # -- queued writes (after MULTI) -----------------------------------------

    def set(self, key, value) -> _FakePipeline:
        self._queue.append(("set", (key, value)))
        return self

    def hset(self, key, mapping) -> _FakePipeline:
        self._queue.append(("hset", (key, mapping)))
        return self

    def delete(self, *keys) -> _FakePipeline:
        self._queue.append(("delete", keys))
        return self

    async def execute(self, raise_on_error: bool = True) -> list:
        try:
            for key, snapshot in self._watched.items():
                if self._fake._key_rev.get(key, 0) != snapshot:
                    raise WatchError("watched key changed")
            results: list = []
            for op, args in self._queue:
                results.append(await self._apply(op, args))
            return results
        finally:
            await self.reset()

    async def _apply(self, op: str, args: tuple):
        if op == "set":
            return await self._fake.set(*args)
        if op == "hset":
            return await self._fake.hset(*args)
        if op == "delete":
            return await self._fake.delete(*args)
        raise AssertionError(f"unhandled queued op {op!r}")


@pytest.fixture(autouse=True)
def _no_owned_kinds(monkeypatch: pytest.MonkeyPatch) -> None:
    """An app with no owned kind registered: a principal's end here holds nothing to list, pass or remove."""
    from tai42_skeleton.app import instance
    from tai42_skeleton.app.server import TaiMCP

    monkeypatch.setattr(instance, "_app", TaiMCP(name="access-control"))


class _FakeStorage:
    """The ``tai42_app.storage`` facet: exposes the template manager, matching the
    real ``AppStorage`` shape the auth backend reaches through."""

    def __init__(self) -> None:
        self.resource_manager = FakeTemplateRenderer()


class _FakeAccounts:
    """The ``tai42_app.accounts`` facet: the provider the live serving core has recorded for a name."""

    def active_provider(self, name: str):
        from tai42_skeleton.app.instance import app

        return app._live_serving_core.active_auth_providers.get(name)


class _FakeApp:
    """Minimal ``tai42_app`` impl exposing the members the auth backend reaches."""

    def __init__(self) -> None:
        self.storage = _FakeStorage()
        self.accounts = _FakeAccounts()

    def effective_router_modules(self) -> None:
        # Not a started router deployment: the shared route importer reads this to
        # choose its enumeration universe, and ``None`` selects the whole-package
        # universe (the offline default) rather than a curated served set.
        return None


@contextmanager
def fake_app_bound() -> Iterator[_FakeApp]:
    """A fake app bound onto ``tai42_app`` inside the block, whatever was bound before restored after it.

    The live serving core holds every registered identity provider inside the block, as a boot records them.
    """
    from tai42_contract.app import tai42_app
    from tai42_kit.access_control.registry import get_identity_provider_factory, iter_identity_provider_names_staged

    from tai42_skeleton.access_control.settings import access_control_settings

    from .._process_app import sole_active_auth_providers

    providers = {
        name: get_identity_provider_factory(name)(access_control_settings())
        for name in iter_identity_provider_names_staged()
    }
    app = _FakeApp()
    with sole_active_auth_providers(providers), tai42_app.bound(app):
        yield app


# -- Fake Postgres for the access-control policy store -----------------------


_POLICY_USER_UNIQUE = "access_control_policies_user_id_unique"


def _unwrap(value: Any) -> Any:
    return value.obj if isinstance(value, Json) else value


# The column list every principal SELECT shares (get by id, list); the branch keys on the
# WHERE/ORDER BY tail.
_PRINCIPAL_SELECT = (
    "SELECT user_id, kind, display_name, created_by, disabled, created_at FROM access_control_principals"
)

# The statement a guarded mutation of a principal takes the principal guard's lock with.
GUARD_LOCK_SQL = "SELECT pg_advisory_xact_lock(%s)"
# The statements an owner's write issues, in the store's own words: a share of the principal
# guard's lock, the named records' lock, and the read of the owners' standing.
SHARE_LOCK_SQL = "SELECT pg_advisory_xact_lock_shared(%s)"
RECORD_LOCK_SQL = "SELECT count(pg_advisory_xact_lock(%s, key)) FROM unnest(%s::int4[]) AS key"
PRINCIPALS_READ_SQL = f"{_PRINCIPAL_SELECT} WHERE user_id = ANY(%s)"
# Then the read of the record's transfers not marked landed, and what settles one: its landed mark with the
# read of its former owner's ends not done. The completer reads one again by its id, then deletes it where
# it is not landed.
_TRANSFER_COLUMNS = (
    "id, kind, name, former_owner, former_owner_name, former_owner_kind, owner, owner_name, "
    "transferred_by, transferred_by_name, transferred_at, landed_at"
)
UNLANDED_TRANSFERS_SQL = (
    f"SELECT {_TRANSFER_COLUMNS} FROM owner_transfers "
    "WHERE told_at IS NULL AND landed_at IS NULL AND kind = %(kind)s AND name = ANY(%(names)s) "
    "ORDER BY former_owner"
)
TRANSFER_LANDED_SQL = "UPDATE owner_transfers SET landed_at = now() WHERE id = %(id)s"
TRANSFER_READ_SQL = f"SELECT {_TRANSFER_COLUMNS} FROM owner_transfers WHERE id = %(id)s"
TRANSFER_DELETE_SQL = "DELETE FROM owner_transfers WHERE id = %(id)s"
_OPEN_ENDS_READ = "SELECT id, principal, principal_name, principal_kind,"


def _principal_tuple(row: dict) -> tuple:
    """A principal row as the ``_PRINCIPAL_COLUMNS`` tuple the store reads."""
    return (
        row["user_id"],
        row["kind"],
        row["display_name"],
        row["created_by"],
        row["disabled"],
        row["created_at"],
    )


class _PolicyUserViolation(UniqueViolation):
    """A UniqueViolation carrying the ``user_id`` unique-constraint name, as psycopg
    reports a duplicate policy row (``diag`` is a read-only property, so the name is a
    class attribute)."""

    diag: Any = SimpleNamespace(constraint_name=_POLICY_USER_UNIQUE)


class _PgTxn:
    """Snapshot-and-restore savepoint: rolls the tables back on any exception."""

    def __init__(self, pg: FakeAccessControlPg) -> None:
        self._pg = pg
        self._snapshot: tuple[list[dict], list[dict], list[dict], list[dict], list[dict]] | None = None

    async def __aenter__(self) -> _PgTxn:
        self._snapshot = (
            copy.deepcopy(self._pg.policies),
            copy.deepcopy(self._pg.routes),
            copy.deepcopy(self._pg.principals),
            copy.deepcopy(self._pg.transfers),
            copy.deepcopy(self._pg.conversions),
        )
        self._pg.open_transactions += 1
        self._pg.transactions_opened += 1
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        self._pg.open_transactions -= 1
        if exc_type is not None and self._snapshot is not None:
            (
                self._pg.policies,
                self._pg.routes,
                self._pg.principals,
                self._pg.transfers,
                self._pg.conversions,
            ) = self._snapshot
        return False


class _PgCursor:
    def __init__(self, pg: FakeAccessControlPg) -> None:
        self._pg = pg
        self.rowcount = 0
        self._one: Any = None
        self._all: list = []

    async def __aenter__(self) -> _PgCursor:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def execute(self, query: Query, params: tuple = ()) -> None:
        norm = " ".join(statement_text(query).split())
        pg = self._pg
        pg.executed.append(norm)
        if pg.fault is not None and norm.startswith(pg.fault[0]):
            raise pg.fault[1]
        self._one = None
        self._all = []
        self.rowcount = 0

        if norm.startswith("SELECT COUNT(*) FROM access_control_policies WHERE policy_data"):
            pointer_key, role_name = params
            count = sum(1 for p in pg.policies if (p.get("policy_data") or {}).get(pointer_key) == role_name)
            self._one = (count,)
        elif norm.startswith("INSERT INTO access_control_routes"):
            for url, scope_id, pattern in zip(*params, strict=True):
                existing = next((r for r in pg.routes if r["url"] == url), None)
                if existing is not None:
                    existing["scope_id"] = scope_id
                    existing["pattern"] = pattern
                else:
                    pg.add_route(url, scope_id, pattern)
        elif norm.startswith("INSERT INTO access_control_policies"):
            user_id, scopes, policy_data, condition = params
            if any(p["user_id"] == user_id for p in pg.policies):
                raise _PolicyUserViolation()
            pg.policies.append(
                {
                    "id": pg.next_policy_id(),
                    "user_id": user_id,
                    "scopes": list(scopes),
                    "policy_data": _unwrap(policy_data),
                    "condition": _unwrap(condition),
                }
            )
        elif norm.startswith("DELETE FROM access_control_routes WHERE scope_id"):
            (scope_id,) = params
            before = len(pg.routes)
            pg.routes = [r for r in pg.routes if r["scope_id"] != scope_id]
            self.rowcount = before - len(pg.routes)
        elif norm.startswith("LOCK TABLE access_control_routes"):
            # The lock over the route table's writers; the fake cannot model it.
            pass
        elif norm.startswith("DELETE FROM access_control_routes WHERE url"):
            url, *held = params
            before = len(pg.routes)
            pg.routes = [r for r in pg.routes if r["url"] != url or (held and r["scope_id"] != held[0])]
            self.rowcount = before - len(pg.routes)
        elif norm.startswith("DELETE FROM access_control_policies WHERE user_id"):
            user_id, *of_key = params
            before = len(pg.policies)
            pg.policies = [
                p
                for p in pg.policies
                if p["user_id"] != user_id or (of_key and (p["policy_data"] or {}).get(of_key[0]) != of_key[1])
            ]
            self.rowcount = before - len(pg.policies)
        elif norm.startswith("DELETE FROM access_control_policies WHERE policy_data ->> "):
            claim, value = params
            before = len(pg.policies)
            pg.policies = [p for p in pg.policies if (p["policy_data"] or {}).get(claim) != value]
            self.rowcount = before - len(pg.policies)
        elif norm.startswith("UPDATE access_control_policies SET scopes = array_remove"):
            # Strip the scope and RETURN the committed (post-strip) bodies, mirroring
            # the store's single UPDATE ... array_remove ... RETURNING.
            scope_id, scope_id2 = params
            affected = []
            for p in pg.policies:
                if scope_id2 in p["scopes"]:
                    p["scopes"] = [s for s in p["scopes"] if s != scope_id]
                    affected.append(
                        (
                            p["user_id"],
                            list(p["scopes"]),
                            p["policy_data"],
                            p["condition"],
                        )
                    )
            self.rowcount = len(affected)
            self._all = affected
        elif norm.startswith("UPDATE access_control_policies SET scopes = %s"):
            scopes, policy_data, condition, user_id = params
            for p in pg.policies:
                if p["user_id"] == user_id:
                    p["scopes"] = list(scopes)
                    p["policy_data"] = _unwrap(policy_data)
                    p["condition"] = _unwrap(condition)
                    self.rowcount = 1
        elif norm.startswith("SELECT url, scope_id, pattern FROM access_control_routes WHERE url = ANY"):
            (urls,) = params
            self._all = [(r["url"], r["scope_id"], r["pattern"]) for r in pg.routes if r["url"] in urls]
        elif norm.startswith("SELECT url, scope_id FROM access_control_routes"):
            matched = pg.routes
            if "<>" in norm:
                (public,) = params
                matched = [r for r in matched if r["scope_id"] != public]
            if norm.endswith("ORDER BY url"):
                matched = sorted(matched, key=lambda r: r["url"])
            self._all = [(r["url"], r["scope_id"]) for r in matched]
        elif norm.startswith("SELECT url FROM access_control_routes WHERE scope_id"):
            (scope_id,) = params
            # Emulate the real query's ORDER BY faithfully: sort only when the SQL
            # asks for it, so a dropped ORDER BY surfaces instead of being masked.
            matched = [r for r in pg.routes if r["scope_id"] == scope_id]
            if norm.endswith("ORDER BY url"):
                matched = sorted(matched, key=lambda r: r["url"])
            self._all = [(r["url"],) for r in matched]
        elif norm.startswith("SELECT url, pattern FROM access_control_routes"):
            matched = [r for r in pg.routes if r["pattern"] is not None]
            if norm.endswith("ORDER BY url"):
                matched = sorted(matched, key=lambda r: r["url"])
            self._all = [(r["url"], r["pattern"]) for r in matched]
        elif norm.startswith("SELECT pattern, url FROM access_control_routes"):
            matched = [r for r in pg.routes if r["pattern"] is not None]
            if norm.endswith("ORDER BY url"):
                matched = sorted(matched, key=lambda r: r["url"])
            self._all = [(r["pattern"], r["url"]) for r in matched]
        elif norm.startswith("SELECT scope_id FROM access_control_routes WHERE url"):
            (url,) = params
            row = next((r for r in pg.routes if r["url"] == url), None)
            self._one = (row["scope_id"],) if row is not None else None
        elif norm.startswith("SELECT DISTINCT scope_id FROM access_control_routes WHERE scope_id = ANY"):
            (scope_ids,) = params
            self._all = [(scope_id,) for scope_id in {r["scope_id"] for r in pg.routes} if scope_id in scope_ids]
        elif norm.startswith("SELECT scope_id FROM access_control_routes WHERE scope_id = ANY"):
            # The grant paths' lock-and-validate query. FOR SHARE is a no-op in this
            # single-threaded fake (it cannot model row locks); the scope-validity
            # filter is what the fake exercises.
            scopes, public = params
            self._all = [(r["scope_id"],) for r in pg.routes if r["scope_id"] in scopes and r["scope_id"] != public]
        elif norm.startswith(
            "SELECT user_id, scopes, policy_data, condition FROM access_control_policies "
            "WHERE jsonb_typeof(condition) <> 'null'"
        ):
            matched = sorted(
                (p for p in pg.policies if p.get("condition") is not None),
                key=lambda p: p["user_id"],
            )
            self._all = [(p["user_id"], list(p["scopes"]), p["policy_data"], p["condition"]) for p in matched]
        elif norm.startswith("SELECT user_id, scopes, policy_data, condition FROM access_control_policies"):
            # Mirror ``policy_data ->> key IS NOT NULL``: a row matches when its
            # ``policy_data`` carries the given top-level key with a NON-NULL value (a
            # JSON ``null`` is excluded). Ordered by ``user_id``.
            (claim,) = params
            matched = sorted(
                (p for p in pg.policies if (p.get("policy_data") or {}).get(claim) is not None),
                key=lambda p: p["user_id"],
            )
            self._all = [(p["user_id"], list(p["scopes"]), p["policy_data"], p["condition"]) for p in matched]
        elif norm.startswith("SELECT scopes, policy_data, condition"):
            (user_id,) = params
            p = next((p for p in pg.policies if p["user_id"] == user_id), None)
            self._one = (
                None
                if p is None
                else (
                    list(p["scopes"]),
                    p["policy_data"],
                    p["condition"],
                )
            )
        elif norm.startswith(("SELECT pg_advisory_xact_lock", "SELECT count(pg_advisory_xact_lock(")):
            # A no-op in the single-threaded fake — it cannot model advisory locks.
            self._one = (None,)
        elif norm.startswith(
            "SELECT pr.user_id, pr.kind, p.scopes, p.policy_data, p.condition FROM access_control_principals pr JOIN"
        ):
            (excluding,) = params
            enabled = {
                pr["user_id"]: pr["kind"]
                for pr in pg.principals
                if not pr["disabled"] and pr["user_id"] not in excluding
            }
            self._all = sorted(
                (p["user_id"], enabled[p["user_id"]], list(p["scopes"]), p["policy_data"], p["condition"])
                for p in pg.policies
                if p["user_id"] in enabled
            )
        elif norm.startswith("SELECT works_on FROM principal_ends") or (
            norm.startswith("SELECT id, principal,") and "FROM principal_ends WHERE principal = " in norm
        ):
            # No principal has ended with something to work on in the fake: nothing passes to anyone, no act is open.
            self._all = []
        elif norm.startswith("SELECT EXISTS (SELECT 1 FROM sessions WHERE owner"):
            (owner,) = params
            self._one = (owner in pg.session_owners,)
        elif norm.startswith("UPDATE principal_ends"):
            self.rowcount = 0
        elif norm.startswith(
            "SELECT pr.user_id, p.scopes, p.policy_data, p.condition FROM access_control_principals pr"
        ):
            (user_ids,) = params
            rows = []
            for pr in pg.principals:
                if pr["user_id"] not in user_ids:
                    continue
                p = next((p for p in pg.policies if p["user_id"] == pr["user_id"]), None)
                if p is None:
                    rows.append((pr["user_id"], None, None, None))
                else:
                    rows.append((pr["user_id"], list(p["scopes"]), p["policy_data"], p["condition"]))
            self._all = rows
        elif norm.startswith("INSERT INTO access_control_principals"):
            user_id, kind, display_name, created_by = params
            if any(pr["user_id"] == user_id for pr in pg.principals):
                raise UniqueViolation(f"duplicate principal {user_id!r}")
            row = {
                "user_id": user_id,
                "kind": kind,
                "display_name": display_name,
                "created_by": created_by,
                "disabled": False,
                "created_at": datetime.now(UTC),
            }
            pg.principals.append(row)
            self._one = _principal_tuple(row)
        elif norm.startswith(_PRINCIPAL_SELECT) and "WHERE user_id = ANY" in norm:
            (user_ids,) = params
            self._all = [_principal_tuple(pr) for pr in pg.principals if pr["user_id"] in user_ids]
        elif norm.startswith(_PRINCIPAL_SELECT) and "WHERE user_id" in norm:
            (user_id,) = params
            pr = next((pr for pr in pg.principals if pr["user_id"] == user_id), None)
            self._one = _principal_tuple(pr) if pr is not None else None
        elif norm.startswith(_PRINCIPAL_SELECT) and "ORDER BY" in norm:
            ordered = sorted(pg.principals, key=lambda pr: (pr["created_at"], pr["user_id"]))
            self._all = [_principal_tuple(pr) for pr in ordered]
        elif norm.startswith("SELECT 1 FROM access_control_principals WHERE kind <> %s LIMIT 1"):
            (deployment_kind,) = params
            self._one = (1,) if any(pr["kind"] != deployment_kind for pr in pg.principals) else None
        elif norm.startswith("UPDATE access_control_principals SET display_name"):
            display_name, user_id = params
            pr = next((pr for pr in pg.principals if pr["user_id"] == user_id), None)
            if pr is not None:
                pr["display_name"] = display_name
                self.rowcount = 1
                self._one = _principal_tuple(pr)
            else:
                self._one = None
        elif norm.startswith("UPDATE access_control_principals SET disabled"):
            disabled, user_id = params
            pr = next((pr for pr in pg.principals if pr["user_id"] == user_id), None)
            if pr is not None:
                pr["disabled"] = disabled
                self.rowcount = 1
        elif norm.startswith("DELETE FROM access_control_principals WHERE user_id"):
            (user_id,) = params
            before = len(pg.principals)
            pg.principals = [pr for pr in pg.principals if pr["user_id"] != user_id]
            self.rowcount = before - len(pg.principals)
        elif norm == "DELETE FROM media_conversions WHERE owner = %s":
            (owner,) = params
            before = len(pg.conversions)
            pg.conversions = [row for row in pg.conversions if row["owner"] != owner]
            self.rowcount = before - len(pg.conversions)
        elif norm == UNLANDED_TRANSFERS_SQL:
            named = cast("dict[str, Any]", params)
            self._all = [
                tuple(row[column] for column in _TRANSFER_COLUMNS.split(", "))
                for row in sorted(pg.transfers, key=lambda row: row["former_owner"])
                if row["landed_at"] is None and row["kind"] == named["kind"] and row["name"] in named["names"]
            ]
        elif norm == TRANSFER_READ_SQL:
            row_id = cast("dict[str, Any]", params)["id"]
            row = next((row for row in pg.transfers if row["id"] == row_id), None)
            self._one = None if row is None else tuple(row[column] for column in _TRANSFER_COLUMNS.split(", "))
        elif norm == TRANSFER_LANDED_SQL:
            row_id = cast("dict[str, Any]", params)["id"]
            next(row for row in pg.transfers if row["id"] == row_id)["landed_at"] = datetime.now(UTC)
        elif norm == TRANSFER_DELETE_SQL:
            row_id = cast("dict[str, Any]", params)["id"]
            pg.transfers = [row for row in pg.transfers if row["id"] != row_id]
        elif norm.startswith(_OPEN_ENDS_READ) and "done_at IS NULL" in norm:
            self._all = []
        else:
            raise AssertionError(f"unhandled SQL in fake pg: {norm!r}")

    async def fetchone(self) -> Any:
        return self._one

    async def fetchall(self) -> list:
        return self._all


class _PgConn:
    def __init__(self, pg: FakeAccessControlPg) -> None:
        self._pg = pg

    async def __aenter__(self) -> _PgConn:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    autocommit = False

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value

    def cursor(self) -> _PgCursor:
        return _PgCursor(self._pg)

    async def execute(self, query: Query, params: tuple = ()) -> _PgCursor:
        cursor = _PgCursor(self._pg)
        await cursor.execute(query, params)
        return cursor

    def transaction(self) -> _PgTxn:
        return _PgTxn(self._pg)


class FakeAccessControlPg:
    """In-memory stand-in for the access-control policies, routes and principals tables, the owned records'
    transfers and the media conversions."""

    def __init__(self) -> None:
        self.policies: list[dict] = []
        self.routes: list[dict] = []
        self.principals: list[dict] = []
        self.transfers: list[dict] = []
        self.conversions: list[dict] = []
        self.session_owners: set[str] = set()
        self.executed: list[str] = []
        self.open_transactions = 0
        self.transactions_opened = 0
        self.fault: tuple[str, Exception] | None = None
        self._policy_seq = 0
        self._route_seq = 0

    def connection(self) -> _PgConn:
        return _PgConn(self)

    def next_policy_id(self) -> int:
        self._policy_seq += 1
        return self._policy_seq

    def next_route_id(self) -> int:
        self._route_seq += 1
        return self._route_seq

    # -- seeding / assertion helpers -----------------------------------------

    def add_route(self, url: str, scope_id: str, pattern: str | None = None) -> None:
        self.routes.append({"id": self.next_route_id(), "url": url, "scope_id": scope_id, "pattern": pattern})

    def add_policy(self, user_id: str, scopes: list[str] | None = None, **fields: Any) -> None:
        body = {
            "scopes": list(scopes or []),
            "policy_data": {},
            "condition": None,
        }
        body.update(fields)
        self.policies.append({"id": self.next_policy_id(), "user_id": user_id, **body})

    # ``policy``/``policy_body``/``route`` return ``Any`` (not ``dict | None``) so a
    # test can both compare to ``None`` and subscript the result without a narrowing
    # dance — they are assertion helpers over known-present rows.
    def policy(self, user_id: str) -> Any:
        return next((p for p in self.policies if p["user_id"] == user_id), None)

    def policy_body(self, user_id: str) -> Any:
        """The clean policy body (no ``id``/``user_id``), matching what the store's
        ``get_policy_body`` returns — for asserting the enforced record's contents."""
        p = self.policy(user_id)
        if p is None:
            return None
        return {k: p[k] for k in ("scopes", "policy_data", "condition")}

    def add_principal(
        self,
        user_id: str,
        *,
        kind: str = "human",
        display_name: str = "",
        created_by: str | None = None,
        disabled: bool = False,
    ) -> None:
        self.principals.append(
            {
                "user_id": user_id,
                "kind": kind,
                "display_name": display_name or user_id,
                "created_by": created_by,
                "disabled": disabled,
                "created_at": datetime.now(UTC),
            }
        )

    def add_conversion(self, owner: str | None, tool: str) -> None:
        """A conversion of PDF to Text by ``tool`` in ``owner``'s own list, ``None`` the list for everyone."""
        self.conversions.append(
            {"owner": owner, "from_format": "application/pdf", "to_format": "text/plain", "tool": tool}
        )

    def add_cut_transfer(self, kind: str, name: str, *, former_owner: str, owner: str, transferred_at: datetime) -> str:
        """A transfer of ``kind``'s record ``name`` whose worker stopped before it was marked landed; its id."""
        row_id = f"transfer-{len(self.transfers) + 1}"
        self.transfers.append(
            {
                "id": row_id,
                "kind": kind,
                "name": name,
                "former_owner": former_owner,
                "former_owner_name": former_owner,
                "former_owner_kind": "human",
                "owner": owner,
                "owner_name": owner,
                "transferred_by": owner,
                "transferred_by_name": owner,
                "transferred_at": transferred_at,
                "landed_at": None,
            }
        )
        return row_id

    def principal(self, user_id: str) -> Any:
        return next((pr for pr in self.principals if pr["user_id"] == user_id), None)

    def route(self, url: str) -> Any:
        return next((r for r in self.routes if r["url"] == url), None)

    def scope_urls(self, scope_id: str) -> set[str]:
        return {r["url"] for r in self.routes if r["scope_id"] == scope_id}


def install_access_control_pg(monkeypatch: pytest.MonkeyPatch, fake: FakeAccessControlPg) -> FakeAccessControlPg:
    """Make ``fake`` the access-control store's Postgres: its reads, its transactions, its skeleton pool and its
    principal guard's pool, each replaced in the store's own module. Every other store that opens a transaction
    through ``db.transactions`` gets ``fake`` too, until a test serves that module a Postgres of its own; the
    access-control store keeps ``fake`` then. ``db.reads`` is left as it is for every other store."""
    import tai42_skeleton.access_control.store as store_module
    import tai42_skeleton.db.transactions as transactions_module

    @asynccontextmanager
    async def _reading(conn: None) -> AsyncIterator[Any]:
        async with read_connection(cast("Any", fake)) as own:
            yield own

    @asynccontextmanager
    async def _transaction() -> AsyncIterator[Any]:
        async with fake.connection() as conn, conn.transaction():
            yield conn

    async def _guard_pool(role: str) -> FakeAccessControlPg:
        assert role == store_module.PRINCIPAL_GUARD_ROLE
        return fake

    monkeypatch.setattr(store_module, "skeleton_reading", _reading)
    monkeypatch.setattr(store_module, "skeleton_transaction", _transaction)
    for module in (store_module, transactions_module):
        monkeypatch.setattr(module, "client_ctx", client_ctx_by_class({PostgresClient: fake}))
    monkeypatch.setattr(store_module, "dedicated_pool", _guard_pool)
    return fake


def install_access_control_on(monkeypatch: pytest.MonkeyPatch, fake: FakeAccessControlPg) -> FakeAccessControlPg:
    """Turn access control on over ``fake`` as the access-control store's Postgres, the ownership rule enforced."""
    turn_default_database_on(monkeypatch)
    reset_all_settings()
    install_access_control_pg(monkeypatch, fake)
    set_ownership_gate(monkeypatch, enable=True)
    return fake


def install_access_control_redis(monkeypatch: pytest.MonkeyPatch, fake: FakeRedis) -> FakeRedis:
    """Make ``fake`` every access-control plain Redis: the policy enforcer's, the API-key lifecycle's, the
    policy-version counter's and the default identity provider's."""
    from tai42_identity_redis import redis_api_key_provider

    from tai42_skeleton.access_control import api_key_lifecycle, policy, policy_version

    ctx = client_ctx_yielding(fake)
    for module in (policy, api_key_lifecycle, policy_version, redis_api_key_provider):
        monkeypatch.setattr(module, "client_ctx", ctx)
    return fake


def install_access_control_stores(monkeypatch: pytest.MonkeyPatch, pg: FakeAccessControlPg, redis: FakeRedis) -> None:
    """Serve the access-control store from ``pg`` and every access-control Redis from ``redis``. The store resolves
    its bound database through the registry, so the default database is turned on."""
    turn_default_database_on(monkeypatch)
    install_access_control_pg(monkeypatch, pg)
    install_access_control_redis(monkeypatch, redis)


@pytest.fixture
def isolate_reserved_paths_memo():
    """Drop the module-level SPA-shell reserved-set memo around the test: it outlives any
    single verifier instance, so a warmed or faked surface would leak into the next test."""
    from tai42_skeleton.access_control import verifier as verifier_module

    verifier_module.reset_registered_reserved_paths()
    try:
        yield
    finally:
        verifier_module.reset_registered_reserved_paths()


@pytest.fixture
def held_files(monkeypatch: pytest.MonkeyPatch) -> HeldStoredFiles:
    """The stored files' records over an empty content store, access control on.

    ``jq/acl`` is no stored file until a test records it.
    """
    files = install_held_stored_files(monkeypatch, InMemoryTextStorage({}))
    set_ownership_gate(monkeypatch, enable=True)
    return files


# The operator-set setup token ``operator_token`` pins.
SETUP_TOKEN = "setup-token-xyz"


@pytest.fixture
def operator_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin an operator-set setup token, gate on, so the token resolves without a Redis auto-token."""
    from pydantic import SecretStr

    from tai42_skeleton.access_control.settings import access_control_settings, setup_settings

    monkeypatch.setattr(setup_settings(), "token", SecretStr(SETUP_TOKEN))
    monkeypatch.setattr(setup_settings(), "open", False)
    monkeypatch.setattr(access_control_settings(), "enable", True)


@pytest.fixture
def pg(monkeypatch) -> FakeAccessControlPg:
    """A fake Postgres installed by :func:`install_access_control_pg`."""
    return install_access_control_pg(monkeypatch, FakeAccessControlPg())


# -- the api-key suites: spy identity provider, owner seed, cache-bump counter -----


# The default owner principal every mint in the api-key suites belongs to. Every api key
# belongs to a principal, so a mint names an existing, enabled owner.
OWNER = "owner"

# The refusal a condition naming the absent stored template ``jq/acl`` raises.
ACL_MATCH = "^" + re.escape("stored id 'jq/acl' at condition is not a stored template") + "$"


class SpyApiKeyProvider(ApiKeyIdentityProvider):
    """In-memory api-key identity provider: models the record store the real
    ``tai42-identity-redis`` plugin owns, so the orchestration can be driven without
    a plugin."""

    def __init__(self) -> None:
        self.identities: dict[str, str] = {}
        self.provision_calls: list[str] = []
        self.provision_owners: dict[str, str | None] = {}
        self.revoke_calls: list[str] = []
        self.description_calls: list[tuple[str, str]] = []

    async def validate_token(self, token: str):  # pragma: no cover - unused here
        return None

    async def provision(self, user_id: str, description: str, *, owner_user_id: str) -> str:
        self.provision_calls.append(user_id)
        self.provision_owners[user_id] = owner_user_id
        self.identities[user_id] = description
        return f"sk-{user_id}"

    async def revoke(self, user_id: str) -> bool:
        self.revoke_calls.append(user_id)
        return self.identities.pop(user_id, None) is not None

    async def update_description(self, user_id: str, description: str) -> bool:
        self.description_calls.append((user_id, description))
        if user_id not in self.identities:
            return False
        self.identities[user_id] = description
        return True

    async def has_identity(self, user_id: str) -> bool:
        return user_id in self.identities

    async def list_identities(self) -> list[tuple[str, str]]:
        return list(self.identities.items())


@pytest.fixture
def provider() -> SpyApiKeyProvider:
    """Register a spy provider as ``"redis"`` (the default ``auth_providers`` entry), the test's one provider."""
    spy = SpyApiKeyProvider()
    install_sole_identity_provider(spy)
    return spy


@pytest.fixture
def redis(monkeypatch) -> FakeRedis:
    """The AC Redis backing the live-context delete + the version counter."""
    return install_access_control_redis(monkeypatch, FakeRedis(strings={}))


@pytest.fixture
def seed_owner(pg: FakeAccessControlPg) -> None:
    """Seed the default owner principal every mint belongs to."""
    pg.add_principal(OWNER, kind="human", display_name="Owner")


@pytest.fixture
def bumps(monkeypatch) -> list[int]:
    """Count every policy-version bump a policy writer makes."""
    from tai42_skeleton.access_control import policy_version

    seen: list[int] = []

    async def _bump() -> int:
        seen.append(1)
        return len(seen)

    monkeypatch.setattr(policy_version, "bump_policy_version", _bump)
    return seen


@pytest.fixture
def store_holding(monkeypatch: pytest.MonkeyPatch):
    """Install a template storage holding exactly the given stored ids."""

    def _install(*ids: str) -> InMemoryTextStorage:
        storage = InMemoryTextStorage(dict.fromkeys(ids, ".ok"))
        install_held_stored_files(monkeypatch, storage)
        return storage

    return _install


# -- the seeded default roles, their holders and the auth backend over them ------------------


@pytest.fixture
async def seeded_role_store(monkeypatch: pytest.MonkeyPatch, bound_app):
    """The in-memory versioned store holding the seeded default roles, the role caches reset."""
    import tai42_skeleton.versioning as versioning_module
    from tai42_skeleton.access_control import role_grants as role_grants_module
    from tai42_skeleton.access_control.role_gate import reset_route_index
    from tai42_skeleton.access_control.role_surface import seed_default_roles

    from .._fakes.memory_versioned_store import MemoryVersionedStore

    # The route harness rebinds a minimal app when the bound one has no ``http`` seam; this keeps the fake bound.
    bound_app.http = object()
    mem = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: mem)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    role_grants_module.reset_role_grants_cache()
    reset_route_index()
    await seed_default_roles()
    return mem


@pytest.fixture
def role_holders(seeded_role_store, pg: FakeAccessControlPg) -> FakeAccessControlPg:
    """The seeded roles with one policy holding each: ``ed`` the ``editor`` role, ``vw`` the ``viewer`` role."""
    from tai42_skeleton.access_control.policy_rows import ROLE_POINTER_KEY
    from tai42_skeleton.access_control.role_surface import EDITOR_JQ, VIEWER_JQ

    pg.add_policy("ed", scopes=["*"], condition={"content": EDITOR_JQ}, policy_data={ROLE_POINTER_KEY: "editor"})
    pg.add_policy("vw", scopes=["*"], condition={"content": VIEWER_JQ}, policy_data={ROLE_POINTER_KEY: "viewer"})
    return pg


@pytest.fixture
def role_holders_auth_backend(monkeypatch: pytest.MonkeyPatch, role_holders: FakeAccessControlPg):
    """The auth backend over the role holders' tokens ``ed`` and ``vw`` and an administrator's ``root``."""
    from tai42_skeleton.access_control import policy as policy_module
    from tai42_skeleton.access_control.settings import AccessControlSettings

    from ._auth_backend import TokenTableVerifier, auth_backend

    role_holders.add_policy("root", scopes=["*"])
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    return auth_backend(TokenTableVerifier({"ed": "ed", "vw": "vw", "root": "root"}), AccessControlSettings())
