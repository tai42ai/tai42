"""Fakes for the access_control feature.

Two stand-ins, no real backends:

* :class:`FakeRedis` — the plain-Redis operations the access_control modules and the
  Redis identity provider call, installed behind a module's ``client_ctx`` seam (for
  the policy, API-key lifecycle, policy-version and identity-provider modules by
  :func:`install_access_control_redis`).
* :class:`FakeAccessControlPg` — a stateful in-memory Postgres modelling the two
  policy tables (``access_control_policies`` + ``access_control_routes``), mirroring
  ``tests/versioning/conftest.py``'s ``FakeVersioningPg``: it interprets the store's
  SQL by normalized prefix, snapshots/restores the tables on a transaction rollback,
  enforces the ``UNIQUE`` constraints, and takes an injectable ``fault``. Installed as
  both of the store's pools by :func:`install_access_control_pg`.
"""

from __future__ import annotations

import asyncio
import copy
import fnmatch
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg.errors import UniqueViolation
from redis.exceptions import WatchError
from tai42_contract.access_control.identity import ApiKeyIdentityProvider
from tai42_kit.clients.impl.postgres import Json, PostgresClient
from tai42_kit.clients.testing import client_ctx_by_class, client_ctx_yielding
from tai42_kit.settings import reset_all_settings

from .._deployment_settings import turn_default_database_on
from .._fakes.access_control_gate import set_access_control
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.recording_storage import MappedStorage
from .._fakes.stored_file_ownership import HeldStoredFiles, install_held_stored_files
from .._fakes.template_renderer import FakeTemplateRenderer
from .._identity_provider import install_sole_identity_provider


@pytest.fixture(autouse=True)
def _access_control_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control on for every test here; a test of the gate-off path turns it off itself."""
    set_access_control(monkeypatch, enable=True)


@pytest.fixture(autouse=True)
def _default_database(monkeypatch: pytest.MonkeyPatch) -> None:
    turn_default_database_on(monkeypatch)


class FakeRedis:
    """Matches exactly the redis operations the access_control modules and the Redis identity provider call."""

    def __init__(
        self,
        *,
        strings: dict | None = None,
        hashes: dict | None = None,
        sets: dict | None = None,
        raise_get: Exception | None = None,
        raise_hgetall: Exception | None = None,
    ) -> None:
        self._strings = strings or {}
        self._hashes = hashes or {}
        self._sets: dict[str, set[str]] = sets or {}
        self._raise_get = raise_get
        self._raise_hgetall = raise_hgetall

        # TTL modelling for the claim-link store's ``SET ... EX`` / ``GETDEL``: a
        # per-key deadline against a test-driven clock (``advance`` moves it forward),
        # so ``EX`` is honored deterministically without wall-clock sleeps.
        self._expiry: dict[str, float] = {}
        self._now: float = 0.0

        # Optimistic-lock bookkeeping for the WATCH/MULTI pipeline below. Every
        # write bumps a global revision and stamps it on the touched key; a
        # ``watch`` snapshots those stamps and ``execute`` aborts (WatchError) when
        # a watched key's stamp moved. ``force_conflict_key`` and
        # ``execute_hooks`` let a test drive that abort deterministically, and
        # ``watch_conflicts`` counts the aborts a retry recovered from.
        self._rev = 0
        self._key_rev: dict[str, int] = {}
        self.force_conflict_key: str | None = None
        self.execute_hooks: list[Callable[[], Awaitable[None]]] = []
        self.watch_conflicts = 0

    def policy_version(self) -> int:
        """The ``ac:policy_version`` counter as the bumps left it, ``0`` before the first."""
        return int(self._strings.get("ac:policy_version", "0"))

    def _touch(self, key: str) -> None:
        self._rev += 1
        self._key_rev[key] = self._rev

    def advance(self, seconds: float) -> None:
        """Move the fake clock forward, so a key past its ``EX`` deadline reads as
        expired — the claim-link TTL time-travel helper."""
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
        """Atomic read-and-delete — the claim-link single-use burn. Returns the value
        and removes the key, or ``None`` when absent/expired."""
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

    # -- write / scan surface (the provisioning module's mutations) ----------

    async def set(self, key, value, *, ex=None, nx=False):
        # ``nx``: only write when the key is absent (claim-link create), returning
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

    async def mget(self, keys):
        return [self._strings.get(k) for k in keys]

    async def incr(self, key):
        value = int(self._strings.get(key, "0")) + 1
        self._strings[key] = str(value)
        self._touch(key)
        return value

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            present = any(key in store for store in (self._strings, self._hashes, self._sets))
            self._strings.pop(key, None)
            self._hashes.pop(key, None)
            self._sets.pop(key, None)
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

    async def hget(self, key, field):
        return self._hashes.get(key, {}).get(field)

    async def hdel(self, key, *fields):
        h = self._hashes.get(key, {})
        removed = sum(1 for f in fields if h.pop(f, None) is not None)
        # Redis marks a key modified (invalidating a WATCH) only when HDEL actually
        # removes a field; an HDEL of an absent field is a no-op that must NOT bump
        # the key's watch revision, or an unrelated writer would spuriously abort a
        # concurrent transaction watching this key.
        if removed:
            self._touch(key)
        return removed

    # -- set surface (per-scope ``scope_urls`` aggregate) --------------------
    #
    # SADD/SREM only bump the key's watch revision when they actually change the
    # set — matching redis, which marks a key dirty (and so invalidates a WATCH)
    # only on a real mutation. An empty set is deleted, as redis does, so an
    # existing ``scope_urls`` key always holds at least one url.

    async def sadd(self, key, *members):
        members = {str(m) for m in members}
        s = self._sets.setdefault(key, set())
        added = len(members - s)
        if added:
            s |= members
            self._touch(key)
        return added

    async def srem(self, key, *members):
        s = self._sets.get(key)
        if not s:
            return 0
        removed = len(s & {str(m) for m in members})
        if removed:
            s -= {str(m) for m in members}
            if not s:
                del self._sets[key]
            self._touch(key)
        return removed

    async def smembers(self, key):
        return set(self._sets.get(key, set()))

    async def scard(self, key):
        return len(self._sets.get(key, set()))

    async def sismember(self, key, member):
        return str(member) in self._sets.get(key, set())

    async def scan_iter(self, match):
        # Redis SCAN matches keys across every value type with GLOB semantics, so
        # ``fnmatch`` is the faithful stand-in: a metacharacter mid-``match`` (``*``,
        # ``?``, ``[``) matches exactly as redis would, not merely as a prefix.
        seen: set[str] = set()
        for store in (self._strings, self._hashes, self._sets):
            for key in list(store):
                if key not in seen and fnmatch.fnmatchcase(key, match):
                    seen.add(key)
                    yield key


class _FakePipeline:
    """A faithful in-memory stand-in for a redis-py async WATCH/MULTI pipeline.

    Before ``multi()`` the pipeline is in immediate mode: read commands hit the
    store now and return a value. ``multi()`` opens the transactional block, after
    which write commands are QUEUED (returning the pipeline) and applied together
    only on ``execute()``. ``execute`` first fires any test-injected hook and the
    forced-conflict switch, then aborts with ``WatchError`` if a watched key's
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

    async def hget(self, key, field):
        return await self._fake.hget(key, field)

    async def hgetall(self, key):
        return await self._fake.hgetall(key)

    async def mget(self, keys):
        return await self._fake.mget(keys)

    async def smembers(self, key):
        return await self._fake.smembers(key)

    async def scard(self, key):
        return await self._fake.scard(key)

    async def sismember(self, key, member):
        return await self._fake.sismember(key, member)

    # -- queued writes (after MULTI) -----------------------------------------

    def set(self, key, value) -> _FakePipeline:
        self._queue.append(("set", (key, value)))
        return self

    def delete(self, *keys) -> _FakePipeline:
        self._queue.append(("delete", keys))
        return self

    def hset(self, key, mapping) -> _FakePipeline:
        self._queue.append(("hset", (key, mapping)))
        return self

    def hdel(self, key, *fields) -> _FakePipeline:
        self._queue.append(("hdel", (key, fields)))
        return self

    def sadd(self, key, *members) -> _FakePipeline:
        self._queue.append(("sadd", (key, members)))
        return self

    def srem(self, key, *members) -> _FakePipeline:
        self._queue.append(("srem", (key, members)))
        return self

    async def execute(self, raise_on_error: bool = True) -> list:
        try:
            if self._fake.execute_hooks:
                await self._fake.execute_hooks.pop(0)()
            if self._fake.force_conflict_key is not None:
                self._fake._touch(self._fake.force_conflict_key)
            for key, snapshot in self._watched.items():
                if self._fake._key_rev.get(key, 0) != snapshot:
                    self._fake.watch_conflicts += 1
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
        if op == "delete":
            return await self._fake.delete(*args)
        if op == "hset":
            return await self._fake.hset(*args)
        if op == "hdel":
            key, fields = args
            return await self._fake.hdel(key, *fields)
        if op == "sadd":
            key, members = args
            return await self._fake.sadd(key, *members)
        if op == "srem":
            key, members = args
            return await self._fake.srem(key, *members)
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
    """The ``tai42_app.accounts`` facet: resolves the active provider for a name.

    The real epoch build eagerly instantiates each configured provider and records it;
    here — with no real epoch — the fake resolves it from the identity registry the test
    populated, mirroring what ``probe_identity_provider`` records so the verifier's
    ``active_provider`` lookup finds it."""

    def active_provider(self, name: str):
        from tai42_kit.access_control.registry import get_identity_provider_factory

        from tai42_skeleton.access_control.settings import access_control_settings

        try:
            factory = get_identity_provider_factory(name)
        except KeyError:
            return None
        return factory(access_control_settings())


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
    """A fake app bound onto ``tai42_app`` inside the block, whatever was bound before restored after it."""
    from tai42_contract.app import tai42_app

    app = _FakeApp()
    with tai42_app.bound(app):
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

# The statements an owner's write issues, in the store's own words: a share of the principal
# guard's lock, the named records' lock, and the read of the owners' standing.
SHARE_LOCK_SQL = "SELECT pg_advisory_xact_lock_shared(%s)"
RECORD_LOCK_SQL = "SELECT count(pg_advisory_xact_lock(%s, key)) FROM unnest(%s::int4[]) AS key"
PRINCIPALS_READ_SQL = f"{_PRINCIPAL_SELECT} WHERE user_id = ANY(%s)"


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
    reports a duplicate policy row (``diag`` is a read-only property, so — like
    ``FakeVersioningPg`` — the name is a class attribute)."""

    diag: Any = SimpleNamespace(constraint_name=_POLICY_USER_UNIQUE)


class _PgTxn:
    """Snapshot-and-restore savepoint: rolls the tables back on any exception."""

    def __init__(self, pg: FakeAccessControlPg) -> None:
        self._pg = pg
        self._snapshot: tuple[list[dict], list[dict], list[dict]] | None = None

    async def __aenter__(self) -> _PgTxn:
        self._snapshot = (
            copy.deepcopy(self._pg.policies),
            copy.deepcopy(self._pg.routes),
            copy.deepcopy(self._pg.principals),
        )
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None and self._snapshot is not None:
            self._pg.policies, self._pg.routes, self._pg.principals = self._snapshot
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

    async def execute(self, sql: str, params: tuple = ()) -> None:
        norm = " ".join(sql.split())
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
            url, scope_id, pattern = params
            existing = next((r for r in pg.routes if r["url"] == url), None)
            if existing is not None:
                existing["scope_id"] = scope_id
                existing["pattern"] = pattern
            else:
                pg.routes.append({"id": pg.next_route_id(), "url": url, "scope_id": scope_id, "pattern": pattern})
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
        elif norm.startswith("DELETE FROM access_control_routes WHERE url"):
            (url,) = params
            before = len(pg.routes)
            pg.routes = [r for r in pg.routes if r["url"] != url]
            self.rowcount = before - len(pg.routes)
        elif norm.startswith("DELETE FROM access_control_policies WHERE user_id"):
            (user_id,) = params
            before = len(pg.policies)
            pg.policies = [p for p in pg.policies if p["user_id"] != user_id]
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
        elif norm.startswith("SELECT url, scope_id FROM access_control_routes"):
            if "<>" in norm:
                (public,) = params
                self._all = [(r["url"], r["scope_id"]) for r in pg.routes if r["scope_id"] != public]
            else:
                self._all = [(r["url"], r["scope_id"]) for r in sorted(pg.routes, key=lambda r: r["url"])]
        elif norm.startswith("SELECT url FROM access_control_routes WHERE scope_id"):
            (scope_id,) = params
            # Emulate the real query's ORDER BY faithfully: sort only when the SQL
            # asks for it, so a dropped ORDER BY surfaces instead of being masked.
            matched = [r for r in pg.routes if r["scope_id"] == scope_id]
            if "ORDER BY url" in norm:
                matched = sorted(matched, key=lambda r: r["url"])
            self._all = [(r["url"],) for r in matched]
        elif norm.startswith("SELECT url, pattern FROM access_control_routes"):
            self._all = [
                (r["url"], r["pattern"]) for r in sorted(pg.routes, key=lambda r: r["url"]) if r["pattern"] is not None
            ]
        elif norm.startswith("SELECT pattern, url FROM access_control_routes"):
            self._all = [(r["pattern"], r["url"]) for r in pg.routes if r["pattern"] is not None]
        elif norm.startswith("SELECT scope_id FROM access_control_routes WHERE url"):
            (url,) = params
            row = next((r for r in pg.routes if r["url"] == url), None)
            self._one = (row["scope_id"],) if row is not None else None
        elif norm.startswith("SELECT 1 FROM access_control_routes WHERE scope_id"):
            (scope_id,) = params
            self._one = (1,) if any(r["scope_id"] == scope_id for r in pg.routes) else None
        elif norm.startswith("SELECT scope_id FROM access_control_routes WHERE scope_id = ANY"):
            # The grant paths' lock-and-validate query. FOR SHARE is a no-op in this
            # single-threaded fake (it cannot model row locks); the scope-validity
            # filter is what the fake exercises.
            scopes, public = params
            self._all = [(r["scope_id"],) for r in pg.routes if r["scope_id"] in scopes and r["scope_id"] != public]
        elif norm.startswith(
            "SELECT user_id, scopes, policy_data, condition FROM access_control_policies "
            "WHERE condition ->> 'id' IS NOT NULL"
        ):
            matched = sorted(
                (p for p in pg.policies if (p.get("condition") or {}).get("id") is not None),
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
                pr["user_id"]: pr["kind"] for pr in pg.principals if not pr["disabled"] and pr["user_id"] != excluding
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

    async def execute(self, sql: str, params: tuple = ()) -> _PgCursor:
        cursor = _PgCursor(self._pg)
        await cursor.execute(sql, params)
        return cursor

    def transaction(self) -> _PgTxn:
        return _PgTxn(self._pg)


class FakeAccessControlPg:
    """In-memory stand-in for the two access-control policy tables."""

    def __init__(self) -> None:
        self.policies: list[dict] = []
        self.routes: list[dict] = []
        self.principals: list[dict] = []
        self.executed: list[str] = []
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

    def principal(self, user_id: str) -> Any:
        return next((pr for pr in self.principals if pr["user_id"] == user_id), None)

    def route(self, url: str) -> Any:
        return next((r for r in self.routes if r["url"] == url), None)

    def scope_urls(self, scope_id: str) -> set[str]:
        return {r["url"] for r in self.routes if r["scope_id"] == scope_id}


def install_access_control_pg(monkeypatch: pytest.MonkeyPatch, fake: FakeAccessControlPg) -> FakeAccessControlPg:
    """Make ``fake`` the access-control store's Postgres: its skeleton pool and its principal guard's pool."""
    import tai42_skeleton.access_control.store as store_module

    async def _guard_pool(role: str) -> FakeAccessControlPg:
        assert role == store_module.PRINCIPAL_GUARD_ROLE
        return fake

    monkeypatch.setattr(store_module, "client_ctx", client_ctx_by_class({PostgresClient: fake}))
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
    files = install_held_stored_files(monkeypatch, MappedStorage({}))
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
    """A fake Postgres wired over the store module's ``client_ctx`` and ``dedicated_pool`` seams."""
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

    def _install(*ids: str) -> MappedStorage:
        storage = MappedStorage(dict.fromkeys(ids, ".ok"))
        install_held_stored_files(monkeypatch, storage)
        return storage

    return _install
