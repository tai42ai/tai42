"""Test seams for tai42-accounts-postgres.

Three fakes stand in for the plugin's I/O: ``ScriptedPg`` (a psycopg-shaped seam
recording SQL and replaying fetches, so ``stores.py`` runs without a live DB),
``FakeRedis`` (the rate limiter operations), and the in-memory ``Fake*Store`` /
``FakeAdminServices`` for the provider and route tests. The ``tai42_app`` handle is
bound to a no-op fake at import so the route decorators register cleanly under test.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import importlib
import importlib.resources
import json
import os
import sys
import types
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import psycopg
import pytest
import tai42_kit.doors
from starlette.requests import Request
from tai42_contract.accounts import OwnedChoice
from tai42_contract.accounts.errors import LastAdminError, PrincipalEndRefusedError
from tai42_contract.app import HostedUiPaths
from tai42_contract.doors import DoorDeclaration
from tai42_contract.errors import CompletionOwedError
from tai42_kit.clients import PostgresConnectionSettings, client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import MigrationEntry, apply_migrations, component_store_settings
from tai42_kit.plugins.testing import RecordingLifecycle
from tai42_kit.settings import reset_all_settings

from tai42_accounts_postgres.db import COMPONENT


def accounts_chain_entry() -> MigrationEntry:
    """The plugin's packaged chain as a runner entry on the component's store connection."""
    return MigrationEntry(
        component=COMPONENT,
        migrations_dir=importlib.resources.files("tai42_accounts_postgres").joinpath("migrations"),
        settings=component_store_settings(COMPONENT),
    )


@pytest.fixture(autouse=True)
def _reset_settings_between_tests() -> Any:
    """Drop every cached settings accessor before and after each test.

    The kit's database registry serves what it resolved first until a settings
    reset; a test sets its env before its first read, so each test starts and ends
    with nothing cached.
    """
    reset_all_settings()
    yield
    reset_all_settings()


# -- bind a no-op app handle before any route module imports --------------------

DEFAULT_HOSTED_UI = HostedUiPaths(
    login_path="/login",
    claim_fragment_key="claim",
    invite_query_key="invite",
    oauth_callback_path="/oauth-bridge.html",
    connectors_path="/connectors",
    authorize_path="/authorize",
)


class _FakeHttp:
    # Records each route registration's path -> keyword metadata so a test can assert a
    # route declares a flag (e.g. ``self_service``) at its ``custom_route`` call.
    registrations: ClassVar[dict[str, dict[str, Any]]] = {}

    def custom_route(self, *args: Any, **kwargs: Any):
        path = args[0] if args else kwargs.get("path")
        if path is not None:
            _FakeHttp.registrations[path] = kwargs

        def _decorator(func):
            return func

        return _decorator

    def mount_base(self) -> str:
        # The resolved absolute mount base routes_login.py captures at import — the
        # default login mount; a remap test monkeypatches ``routes_login._MOUNT_BASE``.
        return "/api/login"

    # The deployment's declared hosted-UI addresses; a test overrides them through the
    # ``hosted_ui`` fixture.
    hosted_ui_paths: ClassVar[HostedUiPaths] = DEFAULT_HOSTED_UI

    def hosted_ui(self) -> HostedUiPaths:
        return _FakeHttp.hosted_ui_paths


class _FakeAccounts:
    """The ``tai42_app.accounts`` facet: resolves the current epoch's recorded provider
    instance by name (``wire`` records ``accounts-postgres`` here), so the routes'
    ``service.provider_settings`` resolution finds the provider under test, and answers
    the credential the gate verified (``verified``, set by a test through
    :func:`gate_verified`)."""

    def __init__(self) -> None:
        self.providers: dict[str, object] = {}
        self.verified: str | None = None

    def active_provider(self, name: str) -> object:
        return self.providers.get(name)

    def authenticated_credential(self, request: object) -> str | None:
        return self.verified


class _FakeApp:
    def __init__(self) -> None:
        self.http = _FakeHttp()
        self.lifecycle = RecordingLifecycle()
        self.accounts = _FakeAccounts()


_fake_app = _FakeApp()

from tai42_contract.app import tai42_app  # noqa: E402

tai42_app.bind(_fake_app)


def gate_verified(credential: str | None) -> None:
    """Declare ``credential`` the one the access-control gate verified for the next requests."""
    _fake_app.accounts.verified = credential


def record_provider_settings(settings: object) -> None:
    """Record a provider carrying ``settings`` as the current epoch's active accounts
    provider, so ``service.provider_settings()`` resolves them through the accounts facet
    (replacing the deleted module holder)."""
    _fake_app.accounts.providers["accounts-postgres"] = types.SimpleNamespace(settings=settings)


def reimport_recording_doors(monkeypatch: pytest.MonkeyPatch, module: str) -> list[DoorDeclaration]:
    """Re-import the already-imported ``module`` and return the doors it registers at import.

    The module object, its route registrations and its startup hooks are restored after the test.
    """
    declared: list[DoorDeclaration] = []
    monkeypatch.setattr(tai42_kit.doors, "register_door", declared.append)
    monkeypatch.setattr(_FakeHttp, "registrations", dict(_FakeHttp.registrations))
    monkeypatch.setattr(_fake_app.lifecycle, "startup_hooks", [])
    parent, _, child = module.rpartition(".")
    monkeypatch.setattr(sys.modules[parent], child, sys.modules[module])
    monkeypatch.delitem(sys.modules, module)
    importlib.import_module(module)
    return declared


# -- a psycopg-shaped seam for stores.py ----------------------------------------


class FakeUniqueViolation(psycopg.errors.UniqueViolation):
    """A ``UniqueViolation`` with a programmable ``.diag.constraint_name`` to drive
    the email-taken / id-collision split."""

    def __init__(self, constraint_name: str) -> None:
        super().__init__("duplicate key value violates unique constraint")
        self._constraint = constraint_name

    @property
    def diag(self) -> Any:  # type: ignore[override]
        return types.SimpleNamespace(constraint_name=self._constraint)


class FakeCursor:
    def __init__(self, pg: ScriptedPg) -> None:
        self._pg = pg
        self.rowcount = 0

    async def __aenter__(self) -> FakeCursor:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, sql: str, params: Any = None) -> None:
        self._pg.executed.append((sql, params))
        error = self._pg.pop_error()
        if error is not None:
            raise error
        self.rowcount = self._pg.rowcount

    async def fetchone(self) -> Any:
        return self._pg.pop_fetch()

    async def fetchall(self) -> list[Any]:
        value = self._pg.pop_fetch()
        return value if value is not None else []


class FakeConn:
    def __init__(self, pg: ScriptedPg) -> None:
        self._pg = pg

    async def __aenter__(self) -> FakeConn:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    autocommit = False

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value

    def cursor(self, *args: Any, **kwargs: Any) -> FakeCursor:
        return FakeCursor(self._pg)

    def transaction(self) -> FakeConn:
        return self

    async def execute(self, sql: str, params: Any = None) -> None:
        self._pg.executed.append((sql, params))
        error = self._pg.pop_error()
        if error is not None:
            raise error


class ScriptedPg:
    """A pool stand-in. ``fetches`` are replayed by fetchone/fetchall in order;
    ``errors`` are raised by execute in order (``None`` entries pass)."""

    def __init__(
        self,
        fetches: Sequence[Any] | None = None,
        errors: Sequence[Exception | None] | None = None,
        rowcount: int = 1,
    ) -> None:
        self._fetches = list(fetches or [])
        self._errors = list(errors or [])
        self.rowcount = rowcount
        self.executed: list[tuple[str, Any]] = []

    def pop_fetch(self) -> Any:
        return self._fetches.pop(0) if self._fetches else None

    def pop_error(self) -> Exception | None:
        return self._errors.pop(0) if self._errors else None

    def connection(self) -> FakeConn:
        return FakeConn(self)


# -- a redis seam for the rate limiter -----------------------------------------


class FakeRedis:
    """The string/counter operations the plugin's Redis paths use."""

    def __init__(self, *, raise_on: Exception | None = None) -> None:
        self._values: dict[str, str] = {}
        self._ttls: dict[str, int] = {}
        self._raise_on = raise_on

    def _guard(self) -> None:
        if self._raise_on is not None:
            raise self._raise_on

    async def incr(self, key: str) -> int:
        self._guard()
        value = int(self._values.get(key, "0")) + 1
        self._values[key] = str(value)
        return value

    async def expire(self, key: str, ttl: int) -> bool:
        self._guard()
        self._ttls[key] = ttl
        return True

    async def ttl(self, key: str) -> int:
        self._guard()
        return self._ttls.get(key, -1)

    async def get(self, key: str) -> str | None:
        self._guard()
        return self._values.get(key)

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool | None:
        self._guard()
        if nx and key in self._values:
            return None
        self._values[key] = str(value)
        if ex is not None:
            self._ttls[key] = ex
        return True

    async def delete(self, *keys: str) -> int:
        self._guard()
        removed = 0
        for key in keys:
            if self._values.pop(key, None) is not None:
                removed += 1
            self._ttls.pop(key, None)
        return removed


# -- in-memory store fakes for provider/route tests -----------------------------


def _now() -> datetime:
    return datetime.now(UTC)


class FakeUsersStore:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        # The invitations ``get_member`` reads its ``invited`` flag from, wired by ``invites_store``.
        self.invites: FakeInvitesStore | None = None

    async def create_login(self, user_id: str, email: str, password_hash: str | None = None) -> None:
        from tai42_accounts_postgres.stores import EmailTakenError, LoginExistsError

        if any(r["email"] == email for r in self.rows.values()):
            raise EmailTakenError(email)
        if user_id in self.rows:
            raise LoginExistsError(user_id)
        self.rows[user_id] = {
            "user_id": user_id,
            "email": email,
            "password_hash": password_hash,
            "disabled": False,
            "created_at": _now(),
        }

    async def get_by_email(self, email: str) -> dict[str, Any] | None:
        for row in self.rows.values():
            if row["email"] == email:
                return dict(row)
        return None

    async def get_by_user_id(self, user_id: str) -> dict[str, Any] | None:
        row = self.rows.get(user_id)
        return dict(row) if row is not None else None

    async def get_member(self, user_id: str) -> dict[str, Any] | None:
        row = self.rows.get(user_id)
        if row is None:
            return None
        assert self.invites is not None
        invited = any(
            invite["user_id"] == user_id and self.invites.is_open(invite) for invite in self.invites.rows.values()
        )
        return {
            "user_id": user_id,
            "email": row["email"],
            "created_at": row["created_at"],
            "has_password": row["password_hash"] is not None,
            "invited": invited,
        }

    async def list(self) -> list[dict[str, Any]]:
        return [
            {
                "user_id": r["user_id"],
                "email": r["email"],
                "disabled": r["disabled"],
                "created_at": r["created_at"],
                "has_password": r["password_hash"] is not None,
            }
            for r in self.rows.values()
        ]

    async def set_password_hash(self, user_id: str, password_hash: str) -> None:
        self.rows[user_id]["password_hash"] = password_hash

    async def set_disabled(self, user_id: str, disabled: bool) -> None:
        self.rows[user_id]["disabled"] = disabled

    async def delete(self, user_id: str) -> None:
        self.rows.pop(user_id, None)


class FakeSessionsStore:
    def __init__(self, users: FakeUsersStore) -> None:
        self._users = users
        self.rows: dict[str, dict[str, Any]] = {}

    async def create(self, token_hash: str, user_id: str, absolute_expires_at: Any) -> None:
        self.rows[token_hash] = {
            "user_id": user_id,
            "last_seen_at": _now(),
            "absolute_expires_at": absolute_expires_at,
        }

    async def resolve(self, token_hash: str) -> dict[str, Any] | None:
        row = self.rows.get(token_hash)
        if row is None:
            return None
        user = self._users.rows.get(row["user_id"])
        if user is None:
            return None
        return {
            "user_id": row["user_id"],
            "email": user["email"],
            "disabled": user["disabled"],
            "last_seen_at": row["last_seen_at"],
            "absolute_expires_at": row["absolute_expires_at"],
        }

    async def touch(self, token_hash: str, now: Any) -> None:
        if token_hash in self.rows:
            self.rows[token_hash]["last_seen_at"] = now

    async def delete(self, token_hash: str) -> bool:
        return self.rows.pop(token_hash, None) is not None

    async def delete_for_user(self, user_id: str, keep_token_hash: str | None = None) -> None:
        for th in list(self.rows):
            if self.rows[th]["user_id"] == user_id and th != keep_token_hash:
                del self.rows[th]


class FakeInvitesStore:
    def __init__(self, users: FakeUsersStore) -> None:
        self._users = users
        self.rows: dict[str, dict[str, Any]] = {}
        users.invites = self

    def is_open(self, invite: dict[str, Any]) -> bool:
        user = self._users.rows.get(invite["user_id"])
        return invite["consumed_at"] is None and user is not None and user["password_hash"] is None

    async def create(self, token_hash: str, user_id: str, expires_at: Any) -> None:
        for th in list(self.rows):
            if self.rows[th]["user_id"] == user_id:
                del self.rows[th]
        self.rows[token_hash] = {"user_id": user_id, "expires_at": expires_at, "consumed_at": None}

    async def consume(self, token_hash: str, now: Any) -> str | None:
        row = self.rows.get(token_hash)
        if row is None or not self.is_open(row) or row["expires_at"] <= now:
            return None
        row["consumed_at"] = now
        return row["user_id"]

    async def delete_for_user(self, user_id: str) -> None:
        for th in list(self.rows):
            if self.rows[th]["user_id"] == user_id:
                del self.rows[th]

    async def list_open(self) -> list[dict[str, Any]]:
        joined = []
        for row in self.rows.values():
            if not self.is_open(row):
                continue
            user = self._users.rows[row["user_id"]]
            joined.append(
                {
                    "user_id": user["user_id"],
                    "email": user["email"],
                    "created_at": user["created_at"],
                    "expires_at": row["expires_at"],
                }
            )
        return sorted(joined, key=lambda r: r["created_at"])


@dataclass
class FakeAdminServices:
    """The platform's admin services as the plugin sees them: principals, roles and the last-admin rule.

    Records every call. ``roles`` holds each principal's role (``create_principal`` and
    ``apply_role`` write it, ``remove_policy`` drops it) and ``disabled`` the disabled
    principals; ``principal_roles`` answers from ``roles``; ``remove_person_limits`` is only
    recorded; ``acting`` is the principal acting now. The last-admin rule is the platform's: a
    demotion, a disable or a removal of the last enabled ``admin`` raises ``LastAdminError`` with
    nothing written. ``known_roles`` mirrors role application: a name outside it raises
    ``KeyError`` before writing. ``None`` accepts every name. ``fail_apply_role`` fails role application
    with a store fault. The principals in
    ``holding`` hold things nobody can receive: their disable and removal raise
    ``PrincipalEndRefusedError`` with nothing written. The principals in ``owning`` own things the
    keep-or-delete choice decides: their removal with no choice raises it too. The principals in ``owing`` land their
    create, role, disable, enable or removal and raise ``CompletionOwedError`` for what the platform still owes of it.

    ``guard`` is the principal guard: a disable's or enable's flip and its ``credential_write`` run
    holding it; ``observe_under_guard``, where set, is called after
    the write while the guard is held, its answers kept in ``observed_under_guard``. With
    ``disable_step_release`` set, a disable then holds its end's step under the guard, setting
    ``disable_step_reached``, until the test sets the release; the call returns only after.
    ``guard_waiters`` counts the calls waiting for the guard.
    """

    calls: list[tuple[Any, ...]] = field(default_factory=list)
    fail_apply_role: bool = False
    acting: str | None = None
    known_roles: set[str] | None = None
    roles: dict[str, str | None] = field(default_factory=dict)
    disabled: set[str] = field(default_factory=set)
    holding: set[str] = field(default_factory=set)
    owning: set[str] = field(default_factory=set)
    owing: set[str] = field(default_factory=set)
    guard: asyncio.Lock = field(default_factory=asyncio.Lock)
    guard_waiters: int = 0
    observe_under_guard: Callable[[], Any] | None = None
    observed_under_guard: list[Any] = field(default_factory=list)
    disable_step_reached: asyncio.Event = field(default_factory=asyncio.Event)
    disable_step_release: asyncio.Event | None = None

    def _refuse_if_last_admin(self, user_id: str) -> None:
        if self.roles.get(user_id) != "admin" or user_id in self.disabled:
            return
        others = [uid for uid, role in self.roles.items() if uid != user_id and role == "admin"]
        if not [uid for uid in others if uid not in self.disabled]:
            raise LastAdminError("the last enabled admin principal cannot be demoted, disabled or deleted")

    def _refuse_if_holding(self, user_id: str) -> None:
        if user_id in self.holding:
            raise PrincipalEndRefusedError(
                f"the end of principal {user_id} has 1 things to settle and no administrator is bound to perform it"
            )

    def _raise_if_owing(self, user_id: str, change: str) -> None:
        if user_id in self.owing:
            raise CompletionOwedError(
                f"principal {user_id} was {change}", "its end is not yet complete", RuntimeError("vendor down")
            )

    async def create_principal(
        self,
        user_id: str,
        *,
        kind: str,
        display_name: str,
        created_by: str | None,
        role: str,
    ) -> None:
        self.calls.append(("create_principal", user_id, kind, display_name, created_by, role))
        if self.known_roles is not None and role not in self.known_roles:
            raise KeyError(f"unknown role: {role!r}")
        if self.fail_apply_role:
            raise RuntimeError("apply_role boom")
        self.roles[user_id] = role
        self._raise_if_owing(user_id, f"created with the role {role}")

    async def apply_role(self, user_id: str, role: str) -> None:
        self.calls.append(("apply_role", user_id, role))
        if self.known_roles is not None and role not in self.known_roles:
            raise KeyError(f"unknown role: {role!r}")
        if self.fail_apply_role:
            raise RuntimeError("apply_role boom")
        if role != "admin":
            self._refuse_if_last_admin(user_id)
        self.roles[user_id] = role
        self._raise_if_owing(user_id, f"given the role {role}")

    def acting_principal(self) -> str | None:
        return self.acting

    async def role_exists(self, role: str) -> bool:
        return self.known_roles is None or role in self.known_roles

    async def remove_policy(self, user_id: str, owned: OwnedChoice | None) -> None:
        self.calls.append(("remove_policy", user_id, owned))
        if user_id not in self.roles:
            raise KeyError(f"cannot remove unknown principal: {user_id!r}")
        self._refuse_if_last_admin(user_id)
        self._refuse_if_holding(user_id)
        if user_id in self.owning and owned is None:
            raise PrincipalEndRefusedError(f"{user_id} owns things: choose to keep or delete them")
        self.roles.pop(user_id)
        self.disabled.discard(user_id)
        self._raise_if_owing(user_id, "removed")

    async def set_user_disabled(
        self, user_id: str, disabled: bool, *, credential_write: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        self.calls.append(("set_user_disabled", user_id, str(disabled)))
        async with self._guarded():
            if disabled:
                self._refuse_if_last_admin(user_id)
                self._refuse_if_holding(user_id)
                self.disabled.add(user_id)
            else:
                self.disabled.discard(user_id)
            if credential_write is not None:
                await credential_write()
            if self.observe_under_guard is not None:
                self.observed_under_guard.append(self.observe_under_guard())
        if disabled and self.disable_step_release is not None:
            async with self._guarded():
                self.disable_step_reached.set()
                await self.disable_step_release.wait()
        self._raise_if_owing(user_id, "disabled" if disabled else "enabled")

    @contextlib.asynccontextmanager
    async def _guarded(self) -> AsyncIterator[None]:
        self.guard_waiters += 1
        try:
            await self.guard.acquire()
        finally:
            self.guard_waiters -= 1
        try:
            yield
        finally:
            self.guard.release()

    async def principal_roles(self, user_ids: Sequence[str]) -> dict[str, str | None]:
        self.calls.append(("principal_roles", tuple(user_ids)))
        return {uid: self.roles[uid] for uid in user_ids if uid in self.roles}

    async def remove_person_limits(self, person: str) -> None:
        self.calls.append(("remove_person_limits", person))


@dataclass
class FakeProviderSettings:
    redis: Any = None
    admin: Any = None


def future(seconds: int = 3600) -> datetime:
    return _now() + timedelta(seconds=seconds)


def past(seconds: int = 3600) -> datetime:
    return _now() - timedelta(seconds=seconds)


def build_request(
    body: Any = None,
    *,
    method: str = "POST",
    client: tuple[str, int] | None = ("198.51.100.7", 40000),
    headers: dict[str, str] | None = None,
    path_params: dict[str, str] | None = None,
) -> Request:
    """A Starlette ``Request`` with a JSON body, client peer, headers, and path
    params — enough to drive a route handler directly."""
    payload = json.dumps(body).encode() if body is not None else b""
    header_items = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope: dict[str, Any] = {
        "type": "http",
        "method": method,
        "headers": header_items,
        "client": client,
        "path": "/",
        "query_string": b"",
        "path_params": path_params or {},
    }

    async def _receive() -> dict[str, Any]:
        return {"type": "http.request", "body": payload, "more_body": False}

    return Request(scope, _receive)


def response_json(response: Any) -> Any:
    return json.loads(bytes(response.body))


# -- isolation fixtures ---------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_registries():
    """Keep both module-level registries' registrations across each test so a
    registration never leaks into the next."""
    from tai42_kit.access_control import registry as identity_registry
    from tai42_kit.accounts import registry as accounts_registry

    with identity_registry.registrations_kept(), accounts_registry.registrations_kept():
        yield


@pytest.fixture(autouse=True)
def _reset_plugin_state():
    """Reset the settings cache, the hash gate, and the settings holder so an
    env-dependent test starts clean and never leaks into the next."""
    from tai42_accounts_postgres import hashing
    from tai42_accounts_postgres.settings import accounts_settings

    accounts_settings.cache_clear()
    hashing.reset_hash_gate()
    _fake_app.accounts.providers.clear()
    _fake_app.accounts.verified = None
    yield
    accounts_settings.cache_clear()
    hashing.reset_hash_gate()
    _fake_app.accounts.providers.clear()
    _fake_app.accounts.verified = None


@pytest.fixture(autouse=True)
def _configure_default_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite runs as a deployed plugin: the default database — the component's
    binding target — is configured. Tests asserting the unconfigured path delete
    the password themselves."""
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "test-secret")
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_DB", "tai_test")


@pytest.fixture
def hosted_ui(monkeypatch: pytest.MonkeyPatch):
    """Declare synthetic hosted-UI addresses on the fake app for one test."""

    def _declare(**overrides: str) -> None:
        monkeypatch.setattr(_FakeHttp, "hosted_ui_paths", dataclasses.replace(DEFAULT_HOSTED_UI, **overrides))

    return _declare


@pytest.fixture
def users_store() -> FakeUsersStore:
    return FakeUsersStore()


@pytest.fixture
def sessions_store(users_store: FakeUsersStore) -> FakeSessionsStore:
    return FakeSessionsStore(users_store)


@pytest.fixture
def invites_store(users_store: FakeUsersStore) -> FakeInvitesStore:
    return FakeInvitesStore(users_store)


@pytest.fixture
def admin() -> FakeAdminServices:
    return FakeAdminServices()


@pytest.fixture
def wire(monkeypatch, users_store, sessions_store, invites_store, admin):
    """Wire the in-memory stores + injected services into the plugin and populate
    the settings holder. Returns the pieces for assertions."""
    from tai42_accounts_postgres import service

    monkeypatch.setattr(service, "users_store", lambda: users_store)
    monkeypatch.setattr(service, "sessions_store", lambda: sessions_store)
    monkeypatch.setattr(service, "invites_store", lambda: invites_store)
    settings = FakeProviderSettings(redis=object(), admin=admin)
    # Record a provider instance carrying these settings as the active provider, so
    # ``service.provider_settings()`` resolves them through the accounts facet.
    _fake_app.accounts.providers["accounts-postgres"] = types.SimpleNamespace(settings=settings)
    return types.SimpleNamespace(
        users=users_store,
        sessions=sessions_store,
        invites=invites_store,
        admin=admin,
        settings=settings,
    )


# -- the live-Postgres fixture for the integration suites ----------------

_ACCOUNTS_REAL_PG_ENV = "TAI42_ACCOUNTS_REAL_PG"

# Captured at conftest import, BEFORE the autouse ``_configure_default_database`` fixture
# overrides PG_DB/PG_PASSWORD with its offline placeholders per test: the live-Postgres
# coordinates the operator/CI passes in. The fixture re-applies them so the store reaches
# the configured database instead of the offline unit placeholder.
_LIVE_PG_ENV = {
    key: os.environ[key]
    for key in ("TAI_DATABASE_DEFAULT_PG_DB", "TAI_DATABASE_DEFAULT_PG_PASSWORD")
    if key in os.environ
}


async def _truncate_accounts_tables() -> None:
    async with (
        client_ctx(PostgresClient, component_store_settings(COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        await conn.execute("TRUNCATE accounts_invites, accounts_sessions, accounts_users RESTART IDENTITY")


@pytest.fixture
async def accounts_db(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PostgresConnectionSettings]:
    """The account stores' database, migrated and empty, for a real-Postgres integration
    test — the store settings resolved from the live connection env.

    Needs a live backend: set ``TAI42_ACCOUNTS_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*``
    at a live Postgres; selected without them, the requesting test fails naming the variable.
    The plugin's own shipped migration chain is applied through the kit runner; the account
    tables are truncated on entry and exit so each test owns an empty roster.
    """
    if os.environ.get(_ACCOUNTS_REAL_PG_ENV) not in ("1", "true", "True"):
        pytest.fail(
            f"{_ACCOUNTS_REAL_PG_ENV}=1 is not set: this integration test runs against the live Postgres the "
            "TAI_DATABASE_DEFAULT_PG_* env names (needs the named unique constraints and advisory-lock "
            "serialization the fakes only script, no fake); deselect it with -m 'not integration'",
            pytrace=False,
        )
    for key, value in _LIVE_PG_ENV.items():
        monkeypatch.setenv(key, value)
    reset_all_settings()
    await apply_migrations([accounts_chain_entry()])
    await _truncate_accounts_tables()
    yield component_store_settings(COMPONENT)
    await _truncate_accounts_tables()
