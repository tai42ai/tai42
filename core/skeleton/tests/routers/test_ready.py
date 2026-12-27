"""The ``/ready`` readiness route.

The route pings exactly the backing stores this deployment wired, deduped by
connection identity and pinged concurrently. These tests fake ``client_ctx`` so no
live Redis/Postgres is needed, and read the platform's declared targets through the
readiness registry (or stub it) to isolate the response/dedupe/aggregation behavior
from the real gates.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import cast

import pytest
from pydantic import SecretStr
from pydantic_settings import SettingsConfigDict
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.routing import Route
from starlette.testclient import TestClient
from tai42_contract.access_control.identity import AuthIdentity, IdentityProvider, ReadinessTarget
from tai42_kit.access_control import registry
from tai42_kit.clients import ClientSettings, PostgresConnectionSettings, RedisConnectionSettings
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance
from tai42_skeleton.app.readiness import ReadinessRegistry
from tai42_skeleton.middleware import rate_limit
from tai42_skeleton.routers import health

from .._fakes.access_control_gate import set_access_control
from .._fakes.client_ctx import client_ctx_raising
from .._http_responses import response_json


def _wired() -> list[ReadinessTarget]:
    """The targets the platform's registered subsystems wire under the current settings."""
    return instance.build_app().readiness.wired_targets()


def _stub_wired(monkeypatch: pytest.MonkeyPatch, wired: Sequence[tuple[str, type, ClientSettings]]) -> None:
    """Make the app's readiness registry wire exactly ``wired`` (``(name, client, settings)`` rows)."""
    targets = [ReadinessTarget(*row) for row in wired]
    registry = ReadinessRegistry()
    registry.register("stub", lambda: targets)
    monkeypatch.setattr(instance.build_app(), "_readiness", registry)


def _stub_app(monkeypatch: pytest.MonkeyPatch, *, readiness: ReadinessRegistry, dead: tuple[str, str] | None) -> None:
    """Serve ``/ready`` from a stand-in app with ``readiness`` and a dead-perpetual-task marker of ``dead``."""
    monkeypatch.setattr(
        health.instance,
        "build_app",
        lambda: cast(object, SimpleNamespace(readiness=readiness, dead_perpetual_task=lambda: dead)),
    )


class _RedisBoomError(Exception):
    """Distinct exception type so the test can assert the type name surfaces."""


class _FakeRedis:
    def __init__(self, fail_type: type[Exception] | None) -> None:
        self._fail_type = fail_type

    async def ping(self) -> None:
        if self._fail_type is not None:
            raise self._fail_type("secret-redis-host:6379 unreachable")


class _FakeConn:
    def __init__(self, fail_type: type[Exception] | None) -> None:
        self._fail_type = fail_type

    async def execute(self, sql: str) -> None:
        if self._fail_type is not None:
            raise self._fail_type("secret-pg-host:5432 unreachable")


class _FakePool:
    def __init__(self, fail_type: type[Exception] | None) -> None:
        self._fail_type = fail_type

    def connection(self):
        conn = _FakeConn(self._fail_type)

        @asynccontextmanager
        async def _cm():
            yield conn

        return _cm()


def _make_client_ctx(calls: list, fail_idents: frozenset = frozenset(), fail_type: type[Exception] = RuntimeError):
    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings):
        kwargs = settings.client_kwargs()
        ident = kwargs.get("url") or kwargs.get("dsn")
        calls.append((client_cls.__name__, ident))
        boom = fail_type if ident in fail_idents else None
        if client_cls is RedisClient:
            yield _FakeRedis(boom)
        else:
            yield _FakePool(boom)

    return fake_client_ctx


def _request() -> Request:
    # The handler ignores the request; a bare stand-in cast to Request suffices.
    return cast(Request, object())


async def test_ready_all_healthy_returns_200(monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(health, "client_ctx", _make_client_ctx(calls))
    wired = [
        ("access_control", RedisClient, RedisConnectionSettings(redis_url="redis://ac")),
        ("tool_runs", RedisClient, RedisConnectionSettings(redis_url="redis://shared")),
        ("interactions", RedisClient, RedisConnectionSettings(redis_url="redis://shared")),
        # A Postgres connection needs a password to compose its DSN dedup key (no
        # hidden default), so the wired versioning target supplies one.
        ("versioning", PostgresClient, PostgresConnectionSettings(pg_host="db", pg_password=SecretStr("pw"))),
    ]
    _stub_wired(monkeypatch, wired)

    resp = await health.readiness_check(_request())

    assert resp.status_code == 200
    body = response_json(resp)
    assert body["status"] == "ready"
    assert body["checks"] == {
        "access_control": "ok",
        "tool_runs": "ok",
        "interactions": "ok",
        "versioning": "ok",
    }


async def test_ready_failure_returns_503_type_only(monkeypatch, caplog) -> None:
    calls: list = []
    monkeypatch.setattr(
        health,
        "client_ctx",
        _make_client_ctx(calls, fail_idents=frozenset({"redis://shared"}), fail_type=_RedisBoomError),
    )
    wired = [
        ("access_control", RedisClient, RedisConnectionSettings(redis_url="redis://ac")),
        ("tool_runs", RedisClient, RedisConnectionSettings(redis_url="redis://shared")),
        ("interactions", RedisClient, RedisConnectionSettings(redis_url="redis://shared")),
    ]
    _stub_wired(monkeypatch, wired)

    with caplog.at_level("WARNING", logger=health.logger.name):
        resp = await health.readiness_check(_request())

    assert resp.status_code == 503
    raw = bytes(resp.body)
    body = json.loads(raw)
    assert body["status"] == "not_ready"
    assert body["checks"]["access_control"] == "ok"
    # Both subsystems sharing the failed connection fail together, carrying only
    # the exception TYPE name.
    assert body["checks"]["tool_runs"] == "_RedisBoomError"
    assert body["checks"]["interactions"] == "_RedisBoomError"
    # The exception MESSAGE never reaches the public body...
    assert b"secret-redis-host" not in raw
    # ...but the full detail is in the logs, exactly one warning for the one failed
    # distinct connection.
    assert "secret-redis-host" in caplog.text
    assert sum("readiness ping failed" in rec.getMessage() for rec in caplog.records) == 1


async def test_ping_connection_rejects_an_unknown_client_type(monkeypatch) -> None:
    # A backing-store client type the probe does not know (neither Redis nor Postgres) must
    # surface loudly as that connection's failure — never be pinged as Postgres by a silent
    # catch-all else branch, which would both mis-probe it and hide the wiring bug.
    calls: list = []
    monkeypatch.setattr(health, "client_ctx", _make_client_ctx(calls))

    class _MysteryClient:
        pass

    # The unknown type raises loudly before any ping is dispatched — never a silent Postgres probe.
    with pytest.raises(TypeError, match="_MysteryClient"):
        await health._ping_connection(_MysteryClient, cast(ClientSettings, SimpleNamespace()))
    assert calls == []


async def test_ready_dedupes_shared_connection(monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(health, "client_ctx", _make_client_ctx(calls))
    wired = [
        ("tool_runs", RedisClient, RedisConnectionSettings(redis_url="redis://shared")),
        ("interactions", RedisClient, RedisConnectionSettings(redis_url="redis://shared")),
    ]
    _stub_wired(monkeypatch, wired)

    resp = await health.readiness_check(_request())

    assert resp.status_code == 200
    # One ping for the single shared connection, though two subsystems use it.
    assert len(calls) == 1
    body = response_json(resp)
    assert body["checks"] == {"tool_runs": "ok", "interactions": "ok"}


async def test_ready_dedupes_two_pg_prefixes_on_one_dsn(monkeypatch) -> None:
    # Two Postgres subsystems whose settings carry different env prefixes but resolve
    # to the SAME DSN share one pool (the pool identity is the DSN), so /ready pings
    # that database ONCE — the dedup keys on the pool's own identity, not the raw
    # client kwargs, which still carry the differing prefix.
    calls: list = []
    monkeypatch.setattr(health, "client_ctx", _make_client_ctx(calls))

    class _StoreA(PostgresConnectionSettings):
        model_config = SettingsConfigDict(env_prefix="TAI_DATABASE_ALPHA_")

    class _StoreB(PostgresConnectionSettings):
        model_config = SettingsConfigDict(env_prefix="TAI_DATABASE_BETA_")

    wired = [
        ("marketplace", PostgresClient, _StoreA(pg_host="db", pg_password=SecretStr("pw"))),
        ("tool_meta", PostgresClient, _StoreB(pg_host="db", pg_password=SecretStr("pw"))),
    ]
    _stub_wired(monkeypatch, wired)

    resp = await health.readiness_check(_request())

    assert resp.status_code == 200
    # One DSN -> one pool -> one ping, though two prefixed subsystems ride it.
    assert len(calls) == 1
    body = response_json(resp)
    assert body["checks"] == {"marketplace": "ok", "tool_meta": "ok"}


async def test_ready_two_distinct_dsns_ping_twice(monkeypatch) -> None:
    # Two Postgres subsystems on DIFFERENT DSNs are two distinct pools, so each is
    # pinged on its own.
    calls: list = []
    monkeypatch.setattr(health, "client_ctx", _make_client_ctx(calls))
    wired = [
        ("versioning", PostgresClient, PostgresConnectionSettings(pg_host="db-one", pg_password=SecretStr("pw"))),
        ("marketplace", PostgresClient, PostgresConnectionSettings(pg_host="db-two", pg_password=SecretStr("pw"))),
    ]
    _stub_wired(monkeypatch, wired)

    resp = await health.readiness_check(_request())

    assert resp.status_code == 200
    assert len(calls) == 2
    body = response_json(resp)
    assert body["checks"] == {"versioning": "ok", "marketplace": "ok"}


async def test_wired_connections_gates_out_pg_and_inmemory_hooks(monkeypatch) -> None:
    # connectors + versioning not wired, hooks in-memory: no Postgres check and no
    # hooks check are produced. Hermetic against an ambient PG password — the
    # skeleton store rows are gated on the bound-database password, so an ambient
    # TAI_DATABASE_DEFAULT_PG_PASSWORD would otherwise leak a PostgresClient row and
    # flip the assertion below.
    _quiet_stores(monkeypatch)
    for key in list(os.environ):
        if key.startswith("HOOKS_"):
            monkeypatch.delenv(key, raising=False)

    reset_all_settings()
    try:
        conns = _wired()
    finally:
        reset_all_settings()

    names = [name for name, _, _ in conns]
    classes = [cls for _, cls, _ in conns]
    assert "connectors" not in names
    assert "versioning" not in names
    assert "hooks" not in names
    assert PostgresClient not in classes


async def test_wired_connections_gates_in_stores_when_wired(monkeypatch) -> None:
    _quiet_stores(monkeypatch)
    # A connector store password wires connectors in; a connector Redis URL rides the
    # additional Redis row on top of the Postgres row.
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "pw")
    monkeypatch.setenv("CONNECTOR_STORE_REDIS_URL", "redis://connectors")
    monkeypatch.setenv("HOOKS_REDIS_URL", "redis://hooks")
    reset_all_settings()
    try:
        conns = _wired()
    finally:
        monkeypatch.delenv("CONNECTOR_STORE_REDIS_URL", raising=False)
        reset_all_settings()

    names = [name for name, _, _ in conns]
    classes = [cls for _, cls, _ in conns]
    assert "connectors" in names
    assert "versioning" in names
    assert "hooks" in names
    # connectors contributes both a Postgres and a Redis connection here; versioning
    # contributes a Postgres one.
    connector_classes = {cls for name, cls, _ in conns if name == "connectors"}
    assert connector_classes == {PostgresClient, RedisClient}
    assert PostgresClient in classes


async def test_ready_connectors_pg_only_readies_without_connector_redis(monkeypatch) -> None:
    # The connectors split: a store password wires the Postgres row, but with no
    # connector Redis URL resolving (own var or TAI_DEFAULT_REDIS_URL), no Redis row is
    # emitted — so a Postgres-only connector deploy readies (200) instead of 503ing on a
    # Redis it never wired. Mirrors the tool_runs/interactions redis-url gate shape.
    calls: list = []
    monkeypatch.setattr(health, "client_ctx", _make_client_ctx(calls))
    _quiet_stores(monkeypatch)
    # A password wires connectors on; a host lets the Postgres row compose its DSN.
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "pw")
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_HOST", "db")
    reset_all_settings()
    try:
        wired = _wired()
        resp = await health.readiness_check(_request())
    finally:
        reset_all_settings()

    rows = {(name, cls) for name, cls, _ in wired}
    assert ("connectors", PostgresClient) in rows
    assert ("connectors", RedisClient) not in rows
    assert resp.status_code == 200
    body = response_json(resp)
    assert body["checks"]["connectors"] == "ok"


async def test_wired_connections_gates_sub_mcp_on_redis_url(monkeypatch) -> None:
    # The durable sub-MCP registration store joins the readiness set exactly when
    # SUB_MCP_REDIS_URL is set (same gate shape as hooks): a ``sub_mcp`` Redis check
    # appears with it set, and no ``sub_mcp`` check appears with it unset.
    _quiet_stores(monkeypatch)
    for key in list(os.environ):
        if key.startswith("SUB_MCP_"):
            monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("SUB_MCP_REDIS_URL", "redis://sub-mcp")
    reset_all_settings()
    try:
        wired = _wired()
    finally:
        reset_all_settings()
    sub_mcp = [(name, cls) for name, cls, _ in wired if name == "sub_mcp"]
    assert sub_mcp == [("sub_mcp", RedisClient)]

    monkeypatch.delenv("SUB_MCP_REDIS_URL", raising=False)
    reset_all_settings()
    try:
        wired_unset = _wired()
    finally:
        reset_all_settings()
    assert "sub_mcp" not in [name for name, _, _ in wired_unset]


def _quiet_stores(monkeypatch) -> None:
    # Keep the readiness set to just the feature under test: no skeleton database leaking
    # a store row in, and no Redis-backed subsystem wired. Every DB-backed skeleton store
    # gates on the one bound-database password, so clearing it turns them all off.
    for var in (
        "TAI_DEFAULT_REDIS_URL",
        "TAI_DATABASE_DEFAULT_PG_PASSWORD",
        "TAI_TOOL_RUNS_REDIS_URL",
        "INTERACTIONS_REDIS_URL",
        "CONVERSATIONS_REDIS_URL",
        "TAI_BUS_REDIS_URL",
    ):
        monkeypatch.delenv(var, raising=False)


async def test_wired_connections_gates_marketplace_and_tool_meta_on_pg_password(monkeypatch) -> None:
    # the marketplace + tool-metadata Postgres stores join the readiness set exactly
    # when the skeleton database is configured.
    _quiet_stores(monkeypatch)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "pw")
    reset_all_settings()
    try:
        wired = _wired()
    finally:
        reset_all_settings()
    rows = {(name, cls) for name, cls, _ in wired}
    assert ("marketplace", PostgresClient) in rows
    assert ("tool_meta", PostgresClient) in rows


async def test_wired_connections_omits_marketplace_and_tool_meta_when_unconfigured(monkeypatch) -> None:
    _quiet_stores(monkeypatch)
    reset_all_settings()
    try:
        names = [name for name, _, _ in _wired()]
    finally:
        reset_all_settings()
    assert "marketplace" not in names
    assert "tool_meta" not in names


async def test_wired_connections_omits_tool_runs_and_interactions_when_redis_unset(monkeypatch) -> None:
    # with no localhost default, an unconfigured tool-runs / interactions Redis
    # contributes no readiness row (the feature is cleanly OFF).
    _quiet_stores(monkeypatch)
    reset_all_settings()
    try:
        names = [name for name, _, _ in _wired()]
    finally:
        reset_all_settings()
    assert "tool_runs" not in names
    assert "interactions" not in names


async def test_wired_connections_gates_rate_limit_on_one_enabled_family(monkeypatch) -> None:
    # The rate-limit readiness row rides the ENABLE posture, not any door list: with
    # the default switched off and a SINGLE family switched back on, a configured
    # rate-limit Redis still contributes the rate_limit ping.
    _quiet_stores(monkeypatch)
    monkeypatch.setenv("TAI_RATE_LIMIT_DEFAULT_ENABLED", "false")
    monkeypatch.setenv("TAI_RATE_LIMIT_FAMILIES", '{"trigger": {"enabled": true}}')
    monkeypatch.setenv("TAI_RATE_LIMIT_REDIS_URL", "redis://rl")
    reset_all_settings()
    try:
        wired = _wired()
    finally:
        monkeypatch.delenv("TAI_RATE_LIMIT_REDIS_URL", raising=False)
        reset_all_settings()

    rate_limit = [(name, cls) for name, cls, _ in wired if name == "rate_limit"]
    assert rate_limit == [("rate_limit", RedisClient)]


def test_the_probes_answer_through_the_limiter_with_its_counter_store_down(monkeypatch) -> None:
    down = RedisConnectionSettings(redis_url="redis://rl")
    _stub_wired(monkeypatch, [("rate_limit", RedisClient, down)])
    monkeypatch.setattr(health, "client_ctx", _make_client_ctx([], frozenset({"redis://rl"}), _RedisBoomError))
    monkeypatch.setattr(rate_limit, "client_ctx", client_ctx_raising(_RedisBoomError, "unreachable"))
    monkeypatch.setenv("TAI_RATE_LIMIT_REDIS_URL", "redis://rl")
    reset_all_settings()
    routes = [
        Route("/health", health.health_check, methods=["GET"]),
        Route("/ready", health.readiness_check, methods=["GET"]),
    ]
    client = TestClient(rate_limit.RateLimitMiddleware(Starlette(routes=routes)))
    try:
        live = client.get("/health")
        ready = client.get("/ready")
    finally:
        monkeypatch.delenv("TAI_RATE_LIMIT_REDIS_URL")
        reset_all_settings()
    assert (live.status_code, live.text) == (200, "OK")
    assert ready.status_code == 503
    assert ready.json() == {"status": "not_ready", "checks": {"rate_limit": "_RedisBoomError"}}


async def test_wired_connections_drops_rate_limit_when_every_family_is_off(monkeypatch) -> None:
    # Every family disabled: the limiter charges nothing, so its counter store is not a
    # wired dependency and readiness never 503s on a Redis it will never touch.
    _quiet_stores(monkeypatch)
    monkeypatch.setenv("TAI_RATE_LIMIT_DEFAULT_ENABLED", "false")
    monkeypatch.setenv("TAI_RATE_LIMIT_REDIS_URL", "redis://rl")
    reset_all_settings()
    try:
        names = [name for name, _, _ in _wired()]
    finally:
        monkeypatch.delenv("TAI_RATE_LIMIT_REDIS_URL", raising=False)
        reset_all_settings()

    assert "rate_limit" not in names


async def test_wired_connections_enumerates_identity_provider_generically(monkeypatch) -> None:
    # Core enumerates the ACTIVE identity provider's declared readiness target(s)
    # through the IdentityProvider ABC — it does NOT string-match the provider name
    # "redis". A provider registered under any OTHER name, declaring any store, is
    # health-checked all the same.
    declared = RedisConnectionSettings(redis_url="redis://custom-idp-store")

    class _CustomProvider(IdentityProvider):
        def __init__(self, settings: object) -> None:
            self._settings = settings

        async def validate_token(self, token: str) -> AuthIdentity | None:
            return None

        def readiness_targets(self) -> tuple[ReadinessTarget, ...]:
            return (ReadinessTarget("access_control", RedisClient, declared),)

    registry.register_identity_provider("custom_idp", _CustomProvider)
    set_access_control(monkeypatch, enable=True)
    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", '["custom_idp"]')
    reset_all_settings()
    try:
        conns = _wired()
    finally:
        reset_all_settings()

    # The provider registered under "custom_idp" (never "redis") still contributes its
    # declared target, verbatim — proving core routes through the ABC, not a name match.
    ac = [conn for conn in conns if conn[0] == "access_control" and conn[2] is declared]
    assert ac == [("access_control", RedisClient, declared)]


async def test_ready_names_dead_perpetual_task(monkeypatch) -> None:
    # A dead perpetual task marks the live app; /ready surfaces it as a named
    # readiness failure and 503s, so the worker drains even when every wired store
    # pings clean. The marker is read through ``dead_perpetual_task()``.
    _stub_app(monkeypatch, readiness=ReadinessRegistry(), dead=("tai-worker-bus-subscription", "RuntimeError"))

    resp = await health.readiness_check(_request())

    assert resp.status_code == 503
    body = response_json(resp)
    assert body["status"] == "not_ready"
    assert body["checks"]["perpetual_task:tai-worker-bus-subscription"] == "RuntimeError"


async def test_ready_healthy_when_no_perpetual_task_dead(monkeypatch) -> None:
    # With the marker unset the all-healthy path still returns 200 (no
    # ``perpetual_task:*`` check appears).
    _stub_app(monkeypatch, readiness=ReadinessRegistry(), dead=None)

    resp = await health.readiness_check(_request())

    assert resp.status_code == 200
    body = response_json(resp)
    assert body["status"] == "ready"
    assert not any(name.startswith("perpetual_task:") for name in body["checks"])


async def test_ready_nothing_wired_returns_200_empty(monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(health, "client_ctx", _make_client_ctx(calls))
    _stub_wired(monkeypatch, [])

    resp = await health.readiness_check(_request())

    assert resp.status_code == 200
    body = response_json(resp)
    assert body == {"status": "ready", "checks": {}}
    assert calls == []


async def test_conversations_and_bus_rows_are_wired_with_their_redis(monkeypatch) -> None:
    # The conversation bridge and the worker bus declare their own Redis: each joins the
    # readiness set exactly when its store is configured.
    _quiet_stores(monkeypatch)
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://conversations")
    monkeypatch.setenv("TAI_BUS_REDIS_URL", "redis://bus")
    reset_all_settings()
    try:
        wired = _wired()
    finally:
        reset_all_settings()
    rows = {(target.name, target.client, target.settings.client_kwargs()["url"]) for target in wired}
    assert ("conversations", RedisClient, "redis://conversations") in rows
    assert ("bus", RedisClient, "redis://bus") in rows


async def test_conversations_and_bus_rows_are_absent_when_not_wired(monkeypatch) -> None:
    _quiet_stores(monkeypatch)
    reset_all_settings()
    try:
        names = [target.name for target in _wired()]
    finally:
        reset_all_settings()
    assert "conversations" not in names
    assert "bus" not in names


async def test_a_dead_conversations_redis_fails_readiness(monkeypatch) -> None:
    platform_readiness = instance.build_app().readiness
    calls: list = []
    monkeypatch.setattr(
        health,
        "client_ctx",
        _make_client_ctx(calls, fail_idents=frozenset({"redis://conversations"}), fail_type=_RedisBoomError),
    )
    _stub_app(monkeypatch, readiness=platform_readiness, dead=None)
    _quiet_stores(monkeypatch)
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://conversations")
    monkeypatch.setenv("TAI_BUS_REDIS_URL", "redis://bus")
    reset_all_settings()
    try:
        resp = await health.readiness_check(_request())
    finally:
        reset_all_settings()
    assert resp.status_code == 503
    body = response_json(resp)
    assert body["status"] == "not_ready"
    assert body["checks"]["conversations"] == "_RedisBoomError"
    assert body["checks"]["bus"] == "ok"


def _state_store_gate_reads_its_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    # The suite reports the state store unconfigured by default; these tests read its real gate.
    from tai42_kit.db import component_store_configured

    from tai42_skeleton.states import db as states_db

    monkeypatch.setattr(states_db, "states_store_configured", lambda: component_store_configured("states"))


def _state_store_on_its_own_database(monkeypatch: pytest.MonkeyPatch) -> None:
    # The skeleton database on ``db-main`` and the state store bound to its own ``records`` database.
    _quiet_stores(monkeypatch)
    _state_store_gate_reads_its_binding(monkeypatch)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "pw")
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_HOST", "db-main")
    monkeypatch.setenv("TAI_DB_BINDING_STATES", "records")
    monkeypatch.setenv("TAI_DATABASE_RECORDS_PG_PASSWORD", "pw")
    monkeypatch.setenv("TAI_DATABASE_RECORDS_PG_HOST", "db-records")


async def test_the_state_store_row_follows_its_own_binding(monkeypatch) -> None:
    _state_store_on_its_own_database(monkeypatch)
    reset_all_settings()
    try:
        states = [target for target in _wired() if target.name == "states"]
    finally:
        reset_all_settings()
    assert [target.client for target in states] == [PostgresClient]
    assert "@db-records:" in states[0].settings.client_kwargs()["dsn"]


async def test_a_dead_state_store_database_fails_readiness(monkeypatch) -> None:
    from tai42_kit.db import component_store_settings

    _state_store_on_its_own_database(monkeypatch)
    reset_all_settings()
    try:
        records_dsn = component_store_settings("states").client_kwargs()["dsn"]
        calls: list = []
        monkeypatch.setattr(
            health,
            "client_ctx",
            _make_client_ctx(calls, fail_idents=frozenset({records_dsn}), fail_type=_RedisBoomError),
        )
        resp = await health.readiness_check(_request())
    finally:
        reset_all_settings()
    assert resp.status_code == 503
    body = response_json(resp)
    assert body["checks"]["states"] == "_RedisBoomError"
    assert body["checks"]["versioning"] == "ok"


async def test_the_state_store_on_the_default_database_adds_no_ping(monkeypatch) -> None:
    _quiet_stores(monkeypatch)
    _state_store_gate_reads_its_binding(monkeypatch)
    monkeypatch.delenv("TAI_DB_BINDING_STATES", raising=False)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "pw")
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_HOST", "db-main")
    calls: list = []
    monkeypatch.setattr(health, "client_ctx", _make_client_ctx(calls))
    reset_all_settings()
    try:
        resp = await health.readiness_check(_request())
    finally:
        reset_all_settings()
    assert resp.status_code == 200
    body = response_json(resp)
    assert body["checks"]["states"] == "ok"
    # Every skeleton-database row, the state store's included, rides one pool: one ping.
    assert [client for client, _ in calls].count("PostgresClient") == 1


def _register_provider_with_its_own_store(monkeypatch: pytest.MonkeyPatch, declared: list[ReadinessTarget]) -> None:
    """Register an identity provider whose readiness targets are ``declared`` and make it the only one."""

    class _OwnStoreProvider(IdentityProvider):
        def __init__(self, settings: object) -> None:
            self._settings = settings

        async def validate_token(self, token: str) -> AuthIdentity | None:
            return None

        def readiness_targets(self) -> tuple[ReadinessTarget, ...]:
            return tuple(declared)

    registry.register_identity_provider("own_store_idp", _OwnStoreProvider)
    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", '["own_store_idp"]')


async def test_the_access_control_gate_redis_is_a_row_beside_the_providers_own(monkeypatch) -> None:
    # The gate reads its own Redis on every authenticated request, so it is wired whatever
    # store an identity provider declares for itself.
    _quiet_stores(monkeypatch)
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "true")
    monkeypatch.setenv("ACCESS_CONTROL_REDIS_URL", "redis://ac-gate")
    own = ReadinessTarget("accounts", RedisClient, RedisConnectionSettings(redis_url="redis://accounts"))
    _register_provider_with_its_own_store(monkeypatch, [own])
    reset_all_settings()
    try:
        rows = {(target.name, target.settings.client_kwargs()["url"]) for target in _wired()}
    finally:
        reset_all_settings()
    assert ("access_control", "redis://ac-gate") in rows
    assert ("accounts", "redis://accounts") in rows


async def test_a_dead_access_control_gate_redis_fails_readiness(monkeypatch) -> None:
    _quiet_stores(monkeypatch)
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "true")
    monkeypatch.setenv("ACCESS_CONTROL_REDIS_URL", "redis://ac-gate")
    _register_provider_with_its_own_store(
        monkeypatch, [ReadinessTarget("accounts", RedisClient, RedisConnectionSettings(redis_url="redis://accounts"))]
    )
    calls: list = []
    monkeypatch.setattr(
        health,
        "client_ctx",
        _make_client_ctx(calls, fail_idents=frozenset({"redis://ac-gate"}), fail_type=_RedisBoomError),
    )
    reset_all_settings()
    try:
        resp = await health.readiness_check(_request())
    finally:
        reset_all_settings()
    assert resp.status_code == 503
    body = response_json(resp)
    assert body["checks"]["access_control"] == "_RedisBoomError"
    assert body["checks"]["accounts"] == "ok"


async def test_a_provider_on_the_gate_redis_shares_its_one_ping(monkeypatch) -> None:
    from tai42_skeleton.access_control.settings import access_control_settings

    _quiet_stores(monkeypatch)
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "true")
    monkeypatch.setenv("ACCESS_CONTROL_REDIS_URL", "redis://ac-gate")
    reset_all_settings()
    _register_provider_with_its_own_store(
        monkeypatch, [ReadinessTarget("access_control", RedisClient, access_control_settings().redis)]
    )
    calls: list = []
    monkeypatch.setattr(health, "client_ctx", _make_client_ctx(calls))
    try:
        resp = await health.readiness_check(_request())
    finally:
        reset_all_settings()
    assert resp.status_code == 200
    assert calls.count(("RedisClient", "redis://ac-gate")) == 1
    assert response_json(resp)["checks"]["access_control"] == "ok"


async def test_the_access_control_gate_redis_is_not_wired_when_access_control_is_off(monkeypatch) -> None:
    _quiet_stores(monkeypatch)
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "false")
    monkeypatch.setenv("ACCESS_CONTROL_REDIS_URL", "redis://ac-gate")
    reset_all_settings()
    try:
        names = [target.name for target in _wired()]
    finally:
        reset_all_settings()
    assert "access_control" not in names
