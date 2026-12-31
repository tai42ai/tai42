"""``tai doctor`` — read-only diagnostics.

Covers the exit-code contract (non-zero when any dependency check fails) and the
credential-redaction rule (connection-URL userinfo is masked, never echoed).
"""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import psycopg
import pytest
from click.testing import CliRunner
from pydantic import BaseModel
from redis.exceptions import ConnectionError as RedisConnectionError
from tai42_cli import app as app_module
from tai42_kit.clients import PostgresConnectionSettings
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.db import AdminIdentityIncompleteError, ComponentStatus, DatabaseNotConfiguredError, MigrationEntry
from tai42_kit.settings import NotConfiguredError, reset_all_settings
from tests.marketplace._specs import install_row, make_spec

import tai42_skeleton.app.instance as instance
from tai42_skeleton.app.kind_status import gated_features
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.cli.native import doctor_checks
from tai42_skeleton.cli.native.doctor_checks import Check
from tai42_skeleton.config import ConfigManagerFactory
from tai42_skeleton.db import MigrationChainDiscovery
from tai42_skeleton.db.boot_gate import REMEDIATION
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.environments.layout import BuildInput, server_dir, write_build_record
from tai42_skeleton.marketplace.environments.swap import point_current

from .._fakes.client_ctx import client_ctx_raising
from .._fakes.migration_connection import install_migration_connections
from .conftest import InstalledRowsStore


def test_redact_url_masks_userinfo() -> None:
    assert doctor_checks._redact_url("redis://user:secret@host:6379/0") == "redis://***@host:6379/0"
    assert doctor_checks._redact_url("redis://:secret@host:6379/0") == "redis://***@host:6379/0"
    # No userinfo -> unchanged; unset -> a clear marker, never a blank.
    assert doctor_checks._redact_url("redis://host:6379/0") == "redis://host:6379/0"
    assert doctor_checks._redact_url(None) == "(unset)"


def test_redact_url_prints_no_password_of_the_query() -> None:
    redacted = doctor_checks._redact_url("redis://host:6379/0?username=app&password=secret#part")
    assert redacted == "redis://host:6379/0?***"


def test_doctor_exits_non_zero_when_a_check_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _checks() -> list[Check]:
        return [
            Check("python", doctor_checks.INFO, "3.13.0"),
            Check("redis", doctor_checks.FAIL, "cannot connect to redis://h"),
        ]

    monkeypatch.setattr(doctor_checks, "run_checks", _checks)

    result = CliRunner().invoke(app_module.app, ["doctor"])

    assert result.exit_code == 1
    assert "redis" in result.output
    assert "fail" in result.output


def test_doctor_exits_zero_when_all_checks_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _checks() -> list[Check]:
        return [Check("postgres", doctor_checks.OK, "connected"), Check("redis", doctor_checks.OK, "connected")]

    monkeypatch.setattr(doctor_checks, "run_checks", _checks)

    result = CliRunner().invoke(app_module.app, ["doctor"])

    assert result.exit_code == 0, result.output


def test_doctor_json_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    async def _checks() -> list[Check]:
        return [Check("postgres", doctor_checks.OK, "connected")]

    monkeypatch.setattr(doctor_checks, "run_checks", _checks)

    result = CliRunner().invoke(app_module.app, ["--json", "doctor"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data[0]["check"] == "postgres"


def test_probe_redis_fails_and_redacts_password(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_settings = SimpleNamespace(redis=SimpleNamespace(redis_url="redis://:supersecret@cache:6379/0"))
    monkeypatch.setattr(
        "tai42_skeleton.connectors.settings.connector_store_settings",
        lambda: fake_settings,
    )

    monkeypatch.setattr(doctor_checks, "client_ctx", client_ctx_raising(RedisConnectionError, "Connection refused"))

    check = asyncio.run(doctor_checks._probe_redis())

    assert check.status == doctor_checks.FAIL
    assert "supersecret" not in check.detail
    assert "***" in check.detail


# -- probe internals ---------------------------------------------------------

# A stand-in for the migrator settings the probes only read for a target
# description; the fake client makes the real connection fields irrelevant.
_TARGET = cast("PostgresConnectionSettings", SimpleNamespace(pg_host="db", pg_port=5432, pg_db="tai"))


class _FakeCursor:
    def __init__(self, rows: list[tuple[str]]) -> None:
        self._rows = rows

    async def execute(self, *args: object) -> None:
        return None

    async def fetchall(self) -> list[tuple[str]]:
        return self._rows


class _FakeConn:
    def __init__(self, rows: list[tuple[str]] | None = None) -> None:
        self._rows = rows or []

    async def execute(self, *args: object) -> None:
        return None

    @asynccontextmanager
    async def cursor(self):
        yield _FakeCursor(self._rows)


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    @asynccontextmanager
    async def connection(self):
        yield self._conn


def test_probe_postgres_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor_checks, "client_ctx", client_ctx_yielding(_FakePool(_FakeConn())))
    check = asyncio.run(doctor_checks._probe_postgres(_TARGET))
    assert check.status == doctor_checks.OK
    assert "db:5432/tai" in check.detail


def test_probe_postgres_fail_reports_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor_checks, "client_ctx", client_ctx_raising(psycopg.OperationalError, "connection refused"))
    check = asyncio.run(doctor_checks._probe_postgres(_TARGET))
    assert check.status == doctor_checks.FAIL
    assert "cannot connect to db:5432/tai" in check.detail


_CONNECTION_REFUSALS = pytest.mark.parametrize(
    "refusal",
    [NotConfiguredError("the connection is not configured"), ValueError("the connection URL is malformed")],
    ids=["unset", "malformed"],
)


@_CONNECTION_REFUSALS
def test_probe_postgres_clean_on_an_unusable_connection(monkeypatch: pytest.MonkeyPatch, refusal: Exception) -> None:
    # The kit's named connection error becomes a clean FAIL check line, not a traceback.
    monkeypatch.setattr(doctor_checks, "client_ctx", client_ctx_raising(type(refusal), str(refusal)))
    check = asyncio.run(doctor_checks._probe_postgres(_TARGET))
    assert check.status == doctor_checks.FAIL
    assert check.detail == str(refusal)


def test_probe_redis_clean_on_an_unset_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_settings = SimpleNamespace(redis=SimpleNamespace(redis_url=None))
    monkeypatch.setattr(
        "tai42_skeleton.connectors.settings.connector_store_settings",
        lambda: fake_settings,
    )
    monkeypatch.setattr(doctor_checks, "client_ctx", client_ctx_raising(NotConfiguredError, "no address is set"))
    check = asyncio.run(doctor_checks._probe_redis())
    assert check.status == doctor_checks.FAIL
    assert check.detail == "no address is set"


@pytest.fixture
def redis_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The connector store's settings read from the test's own env, its Redis variables unset."""
    for name in ("CONNECTOR_STORE_REDIS_URL", "TAI_DEFAULT_REDIS_URL"):
        monkeypatch.delenv(name, raising=False)
    reset_all_settings()
    yield
    reset_all_settings()


@pytest.mark.usefixtures("redis_env")
@pytest.mark.parametrize("variable", ["CONNECTOR_STORE_REDIS_URL", "TAI_DEFAULT_REDIS_URL"])
@pytest.mark.parametrize("password", ["pa#tail", "pa/tail", "pa?tail"])
def test_probe_redis_names_the_setting_of_an_unreadable_address(
    monkeypatch: pytest.MonkeyPatch, variable: str, password: str
) -> None:
    # The part of the password before the character reads as the port, which the parser's text quotes.
    monkeypatch.setenv(variable, f"redis://:{password}@cache:6379/0")

    check = asyncio.run(doctor_checks._probe_redis())

    assert check.status == doctor_checks.FAIL
    assert check.detail.startswith(f"{variable} is not a readable Redis address")
    assert "'pa'" not in check.detail
    assert "tail" not in check.detail


@pytest.mark.usefixtures("redis_env")
def test_probe_redis_prints_no_address_whose_password_reads_as_a_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONNECTOR_STORE_REDIS_URL", "redis://:4711#rest@cache:6379/0")
    monkeypatch.setattr(
        doctor_checks, "client_ctx", client_ctx_raising(RedisConnectionError, "Error 111 connecting to localhost:4711")
    )

    check = asyncio.run(doctor_checks._probe_redis())

    assert check.status == doctor_checks.FAIL
    assert "CONNECTOR_STORE_REDIS_URL" in check.detail
    assert "4711" not in check.detail
    assert "rest" not in check.detail


@pytest.mark.usefixtures("redis_env")
def test_probe_redis_prints_no_socket_path_that_starts_in_the_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONNECTOR_STORE_REDIS_URL", "unix://:pa/tail@/run/redis.sock")
    monkeypatch.setattr(
        doctor_checks,
        "client_ctx",
        client_ctx_raising(RedisConnectionError, "Error 2 connecting to unix:/tail@/run/redis.sock"),
    )

    check = asyncio.run(doctor_checks._probe_redis())

    assert check.status == doctor_checks.FAIL
    assert "CONNECTOR_STORE_REDIS_URL" in check.detail
    assert "tail" not in check.detail


@pytest.mark.usefixtures("redis_env")
def test_probe_redis_names_a_malformed_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONNECTOR_STORE_REDIS_URL", "redis://cache:6379/0")
    monkeypatch.setenv("CONNECTOR_STORE_REDIS_MAX_CONNECTIONS", "plenty")

    check = asyncio.run(doctor_checks._probe_redis())

    assert check.status == doctor_checks.FAIL
    assert check.detail.startswith("CONNECTOR_STORE_REDIS_MAX_CONNECTIONS: ")
    assert "plenty" not in check.detail


def _component_status(component: str, *, pending: int, mismatch: int, current_checksum: str | None = "new"):
    from tai42_kit.db import ChecksumMismatch, ComponentStatus, MigrationScript

    scripts = tuple(
        MigrationScript(version=100 + i, name="x", filename=f"{100 + i:04d}_x.sql", checksum="c", sql="")
        for i in range(pending)
    )
    mismatches = tuple(ChecksumMismatch(component, 1, "baseline", "old", current_checksum) for _ in range(mismatch))
    return ComponentStatus(component=component, applied_versions=(1,), pending=scripts, mismatches=mismatches)


def test_probe_schema_up_to_date(monkeypatch: pytest.MonkeyPatch) -> None:
    def _discovery() -> MigrationChainDiscovery:
        return MigrationChainDiscovery(entries=[], skipped=[])

    async def _status(entries: object) -> list:
        return [_component_status("skeleton", pending=0, mismatch=0)]

    monkeypatch.setattr(doctor_checks, "discover_all_migration_chains", _discovery)
    monkeypatch.setattr(doctor_checks, "migration_status", _status)
    check = asyncio.run(doctor_checks._probe_schema())
    assert check.status == doctor_checks.OK
    assert "up to date" in check.detail


def test_probe_schema_out_of_date_names_migrate(monkeypatch: pytest.MonkeyPatch) -> None:
    def _discovery() -> MigrationChainDiscovery:
        return MigrationChainDiscovery(entries=[], skipped=[])

    async def _status(entries: object) -> list:
        return [_component_status("skeleton", pending=2, mismatch=0)]

    monkeypatch.setattr(doctor_checks, "discover_all_migration_chains", _discovery)
    monkeypatch.setattr(doctor_checks, "migration_status", _status)
    check = asyncio.run(doctor_checks._probe_schema())
    assert check.status == doctor_checks.FAIL
    assert "tai db migrate" in check.detail
    assert "skeleton" in check.detail


@pytest.mark.parametrize(
    ("status", "cause"),
    [
        (_component_status("notes", pending=1, mismatch=0), "notes: 1 pending (0100_x.sql)"),
        (_component_status("notes", pending=0, mismatch=1), "notes: checksum mismatch on version(s) 1"),
        (
            _component_status("notes", pending=0, mismatch=1, current_checksum=None),
            "notes: version(s) 1 applied but absent from this version, so the database is ahead of the code",
        ),
    ],
    ids=["pending", "changed file", "database ahead"],
)
def test_probe_schema_reports_a_stale_component_by_its_cause(
    monkeypatch: pytest.MonkeyPatch, status: ComponentStatus, cause: str
) -> None:
    async def _status(entries: object) -> list:
        return [status]

    monkeypatch.setattr(
        doctor_checks, "discover_all_migration_chains", lambda: MigrationChainDiscovery(entries=[], skipped=[])
    )
    monkeypatch.setattr(doctor_checks, "migration_status", _status)
    check = asyncio.run(doctor_checks._probe_schema())
    assert check.status == doctor_checks.FAIL
    assert check.detail == f"out of date: {cause}. {REMEDIATION}"


def _second_database_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """The schema check reads the platform's chains, the second one on a database of its own."""
    import tai42_skeleton.db.discovery as db_discovery

    monkeypatch.setattr(db_discovery, "installed_plugin_specs", lambda reads: ([], []))
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_HOST", "main-host")
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    monkeypatch.setenv("TAI_DB_BINDING_STATES", "notesdb")
    monkeypatch.setenv("TAI_DATABASE_NOTESDB_PG_PASSWORD", "secret")


def test_probe_schema_names_the_database_that_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    _second_database_discovery(monkeypatch)
    monkeypatch.setenv("TAI_DATABASE_NOTESDB_PG_HOST", "notes-host")
    monkeypatch.setenv("TAI_DATABASE_NOTESDB_PG_DB", "notes")
    install_migration_connections(monkeypatch, down={"notes-host": psycopg.OperationalError("connection refused")})

    check = asyncio.run(doctor_checks._probe_schema())

    assert check.status == doctor_checks.FAIL
    assert check.detail == (
        "cannot inspect schema: could not connect to Postgres database 'notesdb' at notes-host:5432/notes: "
        "connection refused"
    )


def test_probe_schema_names_a_malformed_setting_of_a_second_database(monkeypatch: pytest.MonkeyPatch) -> None:
    _second_database_discovery(monkeypatch)
    monkeypatch.setenv("TAI_DATABASE_NOTESDB_PG_PORT", "no-number")

    check = asyncio.run(doctor_checks._probe_schema())

    assert check.status == doctor_checks.FAIL
    assert check.detail.startswith("TAI_DATABASE_NOTESDB_PG_PORT: ")
    assert "no-number" not in check.detail


def test_probe_schema_names_the_unset_host_of_a_second_database(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _unset_host(entries: object) -> list:
        raise NotConfiguredError("the Postgres connection is not configured: set TAI_DATABASE_NOTESDB_PG_HOST.")

    _second_database_discovery(monkeypatch)
    monkeypatch.setattr(doctor_checks, "migration_status", _unset_host)

    check = asyncio.run(doctor_checks._probe_schema())

    assert check.status == doctor_checks.FAIL
    assert check.detail == "the Postgres connection is not configured: set TAI_DATABASE_NOTESDB_PG_HOST."


def test_probe_schema_connection_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def _discovery() -> MigrationChainDiscovery:
        return MigrationChainDiscovery(entries=[], skipped=[])

    async def _boom(entries: object) -> list:
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(doctor_checks, "discover_all_migration_chains", _discovery)
    monkeypatch.setattr(doctor_checks, "migration_status", _boom)
    check = asyncio.run(doctor_checks._probe_schema())
    assert check.status == doctor_checks.FAIL
    assert "cannot inspect schema" in check.detail


def test_probe_schema_bad_chain_is_fail_not_traceback(monkeypatch: pytest.MonkeyPatch) -> None:
    # A malformed installed-plugin chain surfaces as a kit MigrationError from
    # discovery; the probe must render a FAIL giving that error, not crash.
    from tai42_kit.db import MigrationDiscoveryError

    def _discovery() -> MigrationChainDiscovery:
        raise MigrationDiscoveryError("migration file 'oops.sql' does not match the required form")

    async def _status(entries: object) -> list:  # pragma: no cover - discovery fails first
        raise AssertionError("status must not be reached when discovery fails")

    monkeypatch.setattr(doctor_checks, "discover_all_migration_chains", _discovery)
    monkeypatch.setattr(doctor_checks, "migration_status", _status)
    check = asyncio.run(doctor_checks._probe_schema())
    assert check.status == doctor_checks.FAIL
    assert check.detail == "cannot inspect schema: migration file 'oops.sql' does not match the required form"


def test_probe_schema_half_set_admin_is_fail_not_traceback(monkeypatch: pytest.MonkeyPatch) -> None:
    # A half-set admin identity escapes discovery; the probe must render a clean FAIL,
    # not crash.
    def _discovery() -> MigrationChainDiscovery:
        raise AdminIdentityIncompleteError(
            "database 'default' has a half-set admin identity: set BOTH "
            "TAI_DATABASE_DEFAULT_PG_ADMIN_USER and TAI_DATABASE_DEFAULT_PG_ADMIN_PASSWORD, or neither."
        )

    async def _status(entries: object) -> list:  # pragma: no cover - discovery fails first
        raise AssertionError("status must not be reached when discovery fails")

    monkeypatch.setattr(doctor_checks, "discover_all_migration_chains", _discovery)
    monkeypatch.setattr(doctor_checks, "migration_status", _status)
    check = asyncio.run(doctor_checks._probe_schema())
    assert check.status == doctor_checks.FAIL
    assert "half-set admin identity" in check.detail


def test_probe_redis_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_settings = SimpleNamespace(redis=SimpleNamespace(redis_url="redis://cache:6379/0"))
    monkeypatch.setattr(
        "tai42_skeleton.connectors.settings.connector_store_settings",
        lambda: fake_settings,
    )

    class _PingClient:
        async def ping(self) -> bool:
            return True

    monkeypatch.setattr(doctor_checks, "client_ctx", client_ctx_yielding(_PingClient()))
    check = asyncio.run(doctor_checks._probe_redis())
    assert check.status == doctor_checks.OK
    assert "connected to redis://cache:6379/0" in check.detail


# One check per gated feature, after the config mode on every path that reads the settings.
_FEATURES = list(gated_features())


@pytest.fixture
def no_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """No probe of a run of the checks reaches a service."""

    async def _down(settings: object) -> Check:
        return Check("postgres", doctor_checks.FAIL, "down")

    async def _redis() -> Check:
        return Check("redis", doctor_checks.OK, "connected")

    monkeypatch.setattr(doctor_checks, "_probe_postgres", _down)
    monkeypatch.setattr(doctor_checks, "_probe_redis", _redis)


@pytest.mark.usefixtures("no_database")
@pytest.mark.parametrize(
    ("key", "expected"),
    [
        (None, Check("connectors", "info", "off — CONNECTORS_KEK not configured, nothing can be connected")),
        ("a2V5", Check("connectors", "ok", "active — TAI_DATABASE_DEFAULT_PG_PASSWORD, CONNECTORS_KEK configured")),
    ],
    ids=["key unset", "both set"],
)
def test_run_checks_says_whether_the_connectors_have_what_they_need(
    monkeypatch: pytest.MonkeyPatch, key: str | None, expected: Check
) -> None:
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "pw")
    if key is None:
        monkeypatch.delenv("CONNECTORS_KEK", raising=False)
    else:
        monkeypatch.setenv("CONNECTORS_KEK", key)

    checks = asyncio.run(doctor_checks.run_checks())

    assert [c for c in checks if c.name == "connectors"] == [expected]


def test_doctor_exits_zero_with_a_feature_off(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _checks() -> list[Check]:
        return [Check("connectors", doctor_checks.INFO, "off — CONNECTORS_KEK not configured")]

    monkeypatch.setattr(doctor_checks, "run_checks", _checks)

    result = CliRunner().invoke(app_module.app, ["doctor"])

    assert result.exit_code == 0, result.output


@pytest.mark.usefixtures("no_database")
@pytest.mark.parametrize(
    ("variable", "value", "refusal"),
    [
        ("TAI_RATE_LIMIT_DEFAULT_LIMIT", "s3cr3t-value", "default_limit: int_parsing"),
        ("TAI_RATE_LIMIT_FAMILIES", "s3cr3t-value", "families"),
    ],
    ids=["malformed", "not JSON"],
)
def test_run_checks_fails_a_feature_whose_setting_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str, refusal: str
) -> None:
    monkeypatch.setenv(variable, value)

    checks = asyncio.run(doctor_checks.run_checks())

    check = next(c for c in checks if c.name == "rate_limit")
    assert check.status == doctor_checks.FAIL
    assert refusal in check.detail
    assert value not in check.detail


def test_run_checks_includes_schema_when_postgres_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor_checks, "component_migrator_settings", lambda component: _TARGET)

    async def _pg(settings: object) -> Check:
        return Check("postgres", doctor_checks.OK, "connected")

    async def _schema() -> Check:
        return Check("schema", doctor_checks.OK, "all present")

    async def _redis() -> Check:
        return Check("redis", doctor_checks.OK, "connected")

    async def _plugins() -> list[Check]:
        return [Check("plugins: layer", doctor_checks.OK, "0 plugins, no build")]

    monkeypatch.setattr(doctor_checks, "_probe_postgres", _pg)
    monkeypatch.setattr(doctor_checks, "_probe_schema", _schema)
    monkeypatch.setattr(doctor_checks, "_probe_redis", _redis)
    monkeypatch.setattr(doctor_checks, "_probe_plugins", _plugins)

    checks = asyncio.run(doctor_checks.run_checks())
    names = [c.name for c in checks]
    assert names == ["python", "config-mode", *_FEATURES, "postgres", "schema", "plugins: layer", "redis"]


def test_run_checks_skips_schema_when_postgres_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor_checks, "component_migrator_settings", lambda component: _TARGET)

    async def _pg(settings: object) -> Check:
        return Check("postgres", doctor_checks.FAIL, "down")

    async def _schema() -> Check:  # pragma: no cover - must be skipped
        raise AssertionError("schema probe must be skipped when Postgres is unreachable")

    async def _redis() -> Check:
        return Check("redis", doctor_checks.OK, "connected")

    monkeypatch.setattr(doctor_checks, "_probe_postgres", _pg)
    monkeypatch.setattr(doctor_checks, "_probe_schema", _schema)
    monkeypatch.setattr(doctor_checks, "_probe_redis", _redis)

    checks = asyncio.run(doctor_checks.run_checks())
    names = [c.name for c in checks]
    assert "schema" not in names
    assert names == ["python", "config-mode", *_FEATURES, "postgres", "redis"]


def test_run_checks_reports_postgres_fail_when_database_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    def _unconfigured(component: str) -> object:
        raise DatabaseNotConfiguredError("database 'default' is not configured: set TAI_DATABASE_DEFAULT_PG_PASSWORD.")

    monkeypatch.setattr(doctor_checks, "component_migrator_settings", _unconfigured)

    # A plugin with a database of its own is found all the same.
    entry = MigrationEntry("acme-notes", Path("migrations"), _TARGET)

    async def _status(entries: list[MigrationEntry]) -> list:
        assert entries == [entry]
        return [_component_status("acme-notes", pending=1, mismatch=0)]

    async def _plugins() -> list[Check]:  # pragma: no cover - must be skipped
        raise AssertionError("the plugin checks read a table of the platform's database")

    async def _redis() -> Check:
        return Check("redis", doctor_checks.OK, "connected")

    monkeypatch.setattr(
        doctor_checks, "discover_all_migration_chains", lambda: MigrationChainDiscovery(entries=[entry], skipped=[])
    )
    monkeypatch.setattr(doctor_checks, "migration_status", _status)
    monkeypatch.setattr(doctor_checks, "_probe_plugins", _plugins)
    monkeypatch.setattr(doctor_checks, "_probe_redis", _redis)

    checks = asyncio.run(doctor_checks.run_checks())
    names = [c.name for c in checks]
    assert names == ["python", "config-mode", *_FEATURES, "postgres", "schema", "redis"]
    schema = next(c for c in checks if c.name == "schema")
    assert schema.status == doctor_checks.FAIL
    assert "acme-notes" in schema.detail
    postgres = next(c for c in checks if c.name == "postgres")
    assert postgres.status == doctor_checks.FAIL
    assert "is not configured" in postgres.detail


def test_run_checks_names_a_malformed_database_setting_beside_the_other_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PORT", "no-number")

    async def _redis() -> Check:
        return Check("redis", doctor_checks.OK, "connected")

    monkeypatch.setattr(doctor_checks, "_probe_redis", _redis)

    checks = asyncio.run(doctor_checks.run_checks())

    assert [c.name for c in checks] == ["python", "config-mode", *_FEATURES, "postgres", "redis"]
    postgres = next(c for c in checks if c.name == "postgres")
    assert postgres.status == doctor_checks.FAIL
    assert postgres.detail.startswith("TAI_DATABASE_DEFAULT_PG_PORT: ")
    assert "no-number" not in postgres.detail


def _config_store(monkeypatch: pytest.MonkeyPatch, read_env: Callable[[], dict[str, str]]) -> None:
    """The deployment's config store answers a settings read with ``read_env``."""
    from tai42_skeleton.app import applied_env

    monkeypatch.setattr(applied_env, "_loaded_env_keys", set())
    monkeypatch.setattr(ConfigManagerFactory, "create", lambda: SimpleNamespace(read_env=read_env))


@pytest.mark.usefixtures("redis_env")
def test_run_checks_reads_a_database_and_a_redis_kept_only_in_the_stored_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)
    _config_store(
        monkeypatch,
        lambda: {
            "TAI_DATABASE_DEFAULT_PG_HOST": "stored-host",
            "TAI_DATABASE_DEFAULT_PG_PASSWORD": "pw",
            "CONNECTOR_STORE_REDIS_URL": "redis://stored-cache:6379/0",
        },
    )
    monkeypatch.setattr(doctor_checks, "client_ctx", client_ctx_raising(RedisConnectionError, "refused"))

    async def _pg(settings: PostgresConnectionSettings) -> Check:
        return Check("postgres", doctor_checks.FAIL, f"cannot connect to {settings.pg_host}")

    monkeypatch.setattr(doctor_checks, "_probe_postgres", _pg)

    checks = asyncio.run(doctor_checks.run_checks())

    assert next(c for c in checks if c.name == "versioning").status == doctor_checks.OK
    assert [(c.name, c.detail) for c in checks if c.name in ("postgres", "redis")] == [
        ("postgres", "cannot connect to stored-host"),
        ("redis", "cannot connect to redis://stored-cache:6379/0: refused"),
    ]


def test_run_checks_fails_the_config_mode_whose_stored_settings_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    class _StoreDownError(Exception):
        """An error class of the config provider's own."""

    def _down() -> dict[str, str]:
        raise _StoreDownError("the store does not answer")

    _config_store(monkeypatch, _down)

    checks = asyncio.run(doctor_checks.run_checks())

    assert [(c.name, c.status) for c in checks] == [
        ("python", doctor_checks.INFO),
        ("config-mode", doctor_checks.FAIL),
    ]
    assert checks[1].detail == "file: cannot read the stored settings: the store does not answer"


def test_run_checks_never_prints_a_value_the_config_provider_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    class _ProviderSettings(BaseModel):
        port: int

    _config_store(monkeypatch, lambda: _ProviderSettings.model_validate({"port": "s3cr3t-value"}).model_dump())

    checks = asyncio.run(doctor_checks.run_checks())

    assert checks[1].status == doctor_checks.FAIL
    assert checks[1].detail.startswith("file: cannot read the stored settings: port: ")
    assert "s3cr3t-value" not in checks[1].detail


def test_run_checks_reports_postgres_fail_when_admin_identity_half_set(monkeypatch: pytest.MonkeyPatch) -> None:
    def _half_set(component: str) -> object:
        raise AdminIdentityIncompleteError(
            "database 'default' has a half-set admin identity: set BOTH "
            "TAI_DATABASE_DEFAULT_PG_ADMIN_USER and TAI_DATABASE_DEFAULT_PG_ADMIN_PASSWORD, or neither."
        )

    monkeypatch.setattr(doctor_checks, "component_migrator_settings", _half_set)

    async def _schema() -> Check:  # pragma: no cover - must be skipped
        raise AssertionError("schema probe must be skipped when the admin identity is half-set")

    async def _redis() -> Check:
        return Check("redis", doctor_checks.OK, "connected")

    monkeypatch.setattr(doctor_checks, "_probe_schema", _schema)
    monkeypatch.setattr(doctor_checks, "_probe_redis", _redis)

    checks = asyncio.run(doctor_checks.run_checks())
    names = [c.name for c in checks]
    assert names == ["python", "config-mode", *_FEATURES, "postgres", "redis"]
    postgres = next(c for c in checks if c.name == "postgres")
    assert postgres.status == doctor_checks.FAIL
    assert "half-set admin identity" in postgres.detail


def _install_broken_direct_url(monkeypatch: pytest.MonkeyPatch, site: Path) -> None:
    """Put a distribution whose ``direct_url.json`` is not JSON on ``sys.path``."""
    dist_info = site / "tai42_brokenurl-1.0.0.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: tai42-brokenurl\nVersion: 1.0.0\n")
    (dist_info / "direct_url.json").write_text("{ not json")
    (dist_info / "RECORD").write_text(f"{dist_info.name}/METADATA,,\n{dist_info.name}/RECORD,,\n")
    monkeypatch.syspath_prepend(str(site))
    importlib.invalidate_caches()


def _install_nameless_dist_info(monkeypatch: pytest.MonkeyPatch, site: Path) -> None:
    """Put a ``.dist-info`` that holds no ``METADATA`` on ``sys.path``."""
    (site / "stray-1.0.0.dist-info").mkdir(parents=True)
    monkeypatch.syspath_prepend(str(site))
    importlib.invalidate_caches()


_BROKEN_METADATA = {
    "direct-url-not-json": (
        _install_broken_direct_url,
        "distribution 'tai42-brokenurl' records a direct_url.json that is not JSON",
    ),
    "dist-info-without-name": (_install_nameless_dist_info, "stray-1.0.0.dist-info records no Name"),
}


# The operator commands that read the installed metadata to report or recover a deployment
# (``tai serve`` and ``tai backend`` read it at boot too); ``{manifest}`` is a manifest file the
# test writes.
_METADATA_DOORS = [
    ["doctor"],
    ["db", "status"],
    ["db", "migrate"],
    ["setup", "--recover", "--token", "t", "--manifest-path", "{manifest}"],
]


@pytest.mark.parametrize("broken", sorted(_BROKEN_METADATA))
@pytest.mark.parametrize("door", _METADATA_DOORS, ids=lambda door: " ".join(door[:2]))
def test_broken_installed_metadata_is_a_clean_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, door: list[str], broken: str
) -> None:
    # Every door reading the installed metadata names the broken file and exits non-zero
    # without a traceback.
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    monkeypatch.setattr("tai42_skeleton.marketplace.environments.settings.configured_plugins_dir", lambda: None)
    manifest = tmp_path / "manifest.yml"
    manifest.write_text("default_routers: none\n")
    # ``setup --recover`` stamps the path it is given into the environment; set here, the
    # variable is restored when the test ends.
    monkeypatch.setenv("TAI_MANIFEST_PATH", str(manifest))
    argv = [arg.format(manifest=manifest) for arg in door]
    install, expected = _BROKEN_METADATA[broken]
    install(monkeypatch, tmp_path / "site")

    async def _pg(settings: object) -> Check:
        return Check("postgres", doctor_checks.OK, "connected")

    async def _redis() -> Check:
        return Check("redis", doctor_checks.OK, "connected")

    monkeypatch.setattr(doctor_checks, "_probe_postgres", _pg)
    monkeypatch.setattr(doctor_checks, "_probe_redis", _redis)

    # ``setup --recover`` boots the deployment's app up to the installed-metadata read. A
    # fresh app whose boot-manifest read returns the manifest stands in for the process app,
    # so the worker bus and the stored env that read sets up never reach later tests.
    server = TaiMCP(name="metadata-door-under-test")

    async def _read_boot_manifest(*, kind: object) -> Manifest:
        return Manifest.model_validate({"default_routers": "none"})

    monkeypatch.setattr(server, "_read_boot_manifest", _read_boot_manifest)
    monkeypatch.setattr(instance, "_app", server)

    result = CliRunner().invoke(app_module.app, argv)

    assert isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 1
    assert expected in result.output


# -- the plugin environment checks -----------------------------------------------------


def _plugin_probe_seams(monkeypatch: pytest.MonkeyPatch, plugins_dir: Path | None, rows: list[object]) -> list[str]:
    """Serve ``_probe_plugins`` from ``rows`` and ``plugins_dir``; return the lock and store events."""
    events: list[str] = []

    @asynccontextmanager
    async def _shared():
        events.append("lock:shared")
        yield
        events.append("lock:release")

    monkeypatch.setattr("tai42_skeleton.marketplace.locks.fleet_lock_shared", _shared)
    monkeypatch.setattr(
        "tai42_skeleton.marketplace.store.MarketplaceInstallStore", lambda: InstalledRowsStore(rows, events)
    )
    monkeypatch.setattr("tai42_skeleton.marketplace.environments.settings.configured_plugins_dir", lambda: plugins_dir)
    return events


def _toolbox_row() -> object:
    return install_row(make_spec(name="toolbox", package="tai42-fixture-toolbox"))


def test_probe_plugins_reads_the_store_under_the_shared_lock_and_fails_a_stale_layer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events = _plugin_probe_seams(monkeypatch, tmp_path, [_toolbox_row()])

    checks = asyncio.run(doctor_checks._probe_plugins())

    assert events == ["lock:shared", "store:list", "lock:release"]
    assert [(c.name, c.status) for c in checks] == [("plugins: layer", doctor_checks.FAIL)]
    assert checks[0].detail == (
        f"plugin environment is out of date: the plugins directory {tmp_path} does not match the install store "
        "(no current build, missing tai42/toolbox 1.0.0). Run 'tai marketplace rebuild' against this deployment, "
        "then start again"
    )


def test_probe_plugins_passes_an_empty_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _plugin_probe_seams(monkeypatch, tmp_path, [])

    checks = asyncio.run(doctor_checks._probe_plugins())

    assert [(c.name, c.status, c.detail) for c in checks] == [
        ("plugins: layer", doctor_checks.OK, "0 plugins, no build")
    ]


def test_probe_plugins_fails_a_server_directory_the_store_does_not_name_holding_a_current_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    environment = server_dir(tmp_path, "tai42-fixture-srv")
    left = BuildInput(ref="tai42/srv", package="tai42-fixture-srv", version="1.0.0", source="pypi", sha256=None)
    environment.build("s1").mkdir(parents=True)
    write_build_record(environment.build("s1"), [left], [])
    point_current(environment, "s1")
    _plugin_probe_seams(monkeypatch, tmp_path, [])

    checks = asyncio.run(doctor_checks._probe_plugins())

    assert [(c.name, c.status, c.detail) for c in checks] == [
        ("plugins: layer", doctor_checks.OK, "0 plugins, no build"),
        (
            "plugins: server tai42-fixture-srv",
            doctor_checks.FAIL,
            "plugin environment of server package tai42-fixture-srv is out of date: the plugins directory "
            f"{tmp_path} does not match the install store (holds tai42/srv 1.0.0 not recorded). "
            "Run 'tai marketplace rebuild' against this deployment, then start again",
        ),
    ]


def test_probe_plugins_reports_a_left_over_server_directory_with_no_current_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server_dir(tmp_path, "tai42-fixture-srv").builds.mkdir(parents=True)
    _plugin_probe_seams(monkeypatch, tmp_path, [])

    checks = asyncio.run(doctor_checks._probe_plugins())

    assert [(c.name, c.status, c.detail) for c in checks] == [
        ("plugins: layer", doctor_checks.OK, "0 plugins, no build"),
        (
            "plugins: server tai42-fixture-srv",
            doctor_checks.INFO,
            "left over: the install store names no plugin in it; the next install, update or uninstall of a "
            "packaged plugin, or 'tai marketplace rebuild', deletes it",
        ),
    ]


def test_probe_plugins_fails_packaged_plugins_with_no_plugins_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    _plugin_probe_seams(monkeypatch, None, [_toolbox_row()])

    checks = asyncio.run(doctor_checks._probe_plugins())

    assert [(c.name, c.status) for c in checks] == [("plugins", doctor_checks.FAIL)]
    assert checks[0].detail.startswith("installed plugins need TAI_PLUGINS_DIR: 1 packaged plugins are recorded")


def test_probe_plugins_reports_an_unreachable_store_as_a_failing_check(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def _down():
        raise psycopg.OperationalError("connection refused")
        yield

    monkeypatch.setattr("tai42_skeleton.marketplace.locks.fleet_lock_shared", _down)

    checks = asyncio.run(doctor_checks._probe_plugins())

    assert [(c.name, c.status, c.detail) for c in checks] == [
        ("plugins", doctor_checks.FAIL, "cannot read the plugin environments: connection refused")
    ]
