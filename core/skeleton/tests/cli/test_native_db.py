"""``tai db migrate`` / ``tai db status`` — apply and inspect migrations.

No live Postgres: the kit runner (``apply_migrations`` / ``migration_status``) or the
connection it opens is faked. The tests assert the command wiring — migrate
applies and reports, ``--plan`` inspects without applying, status is a clean/CI
gate — and the loud, credential-free failure surfaces (connection failure,
unconfigured connection, a rewritten chain).
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import psycopg
import pytest
from click.testing import CliRunner
from tai42_cli import app as app_module
from tai42_kit.db import (
    AppliedMigration,
    ChecksumMismatchError,
    ComponentStatus,
    DatabaseNotConfiguredError,
    MigrationEntry,
    MigrationScript,
)
from tai42_kit.transport import stdio_launch

from tai42_skeleton.cli.native import db_migrations
from tai42_skeleton.config import ConfigManagerFactory
from tai42_skeleton.db.discovery import MigrationChainDiscovery
from tai42_skeleton.marketplace.environments import activate

from .._fakes.migration_connection import install_migration_connections
from .._fakes.plugin_environment_dists import current_layer_build, install_fake_dist


def _script(version: int, name: str) -> MigrationScript:
    return MigrationScript(version=version, name=name, filename=f"{version:04d}_{name}.sql", checksum="abc", sql="")


def _status(component: str, *, applied: tuple[int, ...], pending: tuple[MigrationScript, ...] = ()) -> ComponentStatus:
    return ComponentStatus(component=component, applied_versions=applied, pending=pending, mismatches=())


@pytest.fixture(autouse=True)
def _no_discovered_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    # Chain discovery is stubbed so the command wiring is exercised without resolving
    # a real database or scanning the installed distributions.
    monkeypatch.setattr(
        db_migrations, "discover_all_migration_chains", lambda: MigrationChainDiscovery(entries=[], skipped=[])
    )


# --- migrate --------------------------------------------------------------


def test_migrate_applies_and_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _apply(entries: object) -> list[AppliedMigration]:
        return [AppliedMigration("skeleton", 1, "baseline", "abc")]

    monkeypatch.setattr(db_migrations, "apply_migrations", _apply)

    result = CliRunner().invoke(app_module.app, ["db", "migrate"])

    assert result.exit_code == 0, result.output
    assert "Applied skeleton 0001_baseline" in result.output
    assert "Applied 1 migration(s)." in result.output


def test_migrate_applies_every_discovered_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    # Migrate discovers every chain first, then applies them all in one run.
    calls: list[str] = []

    async def _apply(entries: object) -> list[AppliedMigration]:
        calls.append("apply:" + ",".join(entry.component for entry in cast("list", entries)))
        return []

    def _discovery() -> MigrationChainDiscovery:
        calls.append("discover")
        entries = cast(
            "list[MigrationEntry]",
            [SimpleNamespace(component=name) for name in ("skeleton", "states", "tai42-widget")],
        )
        return MigrationChainDiscovery(entries=entries, skipped=[])

    monkeypatch.setattr(db_migrations, "apply_migrations", _apply)
    monkeypatch.setattr(db_migrations, "discover_all_migration_chains", _discovery)

    result = CliRunner().invoke(app_module.app, ["db", "migrate"])

    assert result.exit_code == 0, result.output
    assert calls == ["discover", "apply:skeleton,states,tai42-widget"]


def test_migrate_activates_the_plugin_layer_before_it_applies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # A Python member imports its own package, which the layer's current build holds.
    package = "tai42_fixture_migrated"
    install_fake_dist(current_layer_build(tmp_path), package, "1.0.0")
    monkeypatch.setattr(activate, "configured_plugins_dir", lambda: tmp_path)
    monkeypatch.setattr(activate._ACTIVE, "target", None)
    monkeypatch.setattr(stdio_launch, "_LAUNCH", stdio_launch._no_exposed_commands)
    monkeypatch.setattr(sys, "path", [*sys.path])
    imported: list[int] = []

    async def _apply(entries: object) -> list[AppliedMigration]:
        imported.append(importlib.import_module(package).VALUE)
        return []

    monkeypatch.setattr(db_migrations, "apply_migrations", _apply)

    try:
        result = CliRunner().invoke(app_module.app, ["db", "migrate"])
    finally:
        sys.modules.pop(package, None)

    assert result.exit_code == 0, result.output
    assert imported == [1]


_PRINTING_THEN_FAILING = """
import sys

from tai42_cli.main import main
from tai42_kit.db import MigrationError
from tai42_skeleton.cli.native import db_migrations
from tai42_skeleton.db.discovery import MigrationChainDiscovery


async def apply(entries):
    print("converted 3 records")
    raise MigrationError("migration 0002_convert.py failed")


db_migrations._apply_stored_settings = lambda: None
db_migrations.discover_all_migration_chains = lambda: MigrationChainDiscovery(entries=[], skipped=[])
db_migrations.apply_migrations = apply
sys.argv = ["tai", "db", "migrate"]
main()
"""


def test_migrate_tells_its_failure_after_what_a_step_printed() -> None:
    env = {name: value for name, value in os.environ.items() if name != "PYTHONUNBUFFERED"}

    ran = subprocess.run(
        [sys.executable, "-c", _PRINTING_THEN_FAILING],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
        check=False,
    )

    assert ran.returncode == 1
    assert ran.stdout.splitlines() == ["converted 3 records", "Error: migration 0002_convert.py failed"]


def test_migrate_json_reports_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    async def _apply(entries: object) -> list[AppliedMigration]:
        return [AppliedMigration("skeleton", 1, "baseline", "abc")]

    monkeypatch.setattr(db_migrations, "apply_migrations", _apply)

    result = CliRunner().invoke(app_module.app, ["--json", "db", "migrate"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data == {
        "applied": [{"component": "skeleton", "version": 1, "name": "baseline"}],
        "skipped_chains": [],
        "unlocatable": [],
    }


def test_migrate_plan_json_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    async def _status_fn(entries: object) -> list[ComponentStatus]:
        return [_status("skeleton", applied=(1,), pending=(_script(2, "add_thing"),))]

    monkeypatch.setattr(db_migrations, "migration_status", _status_fn)

    result = CliRunner().invoke(app_module.app, ["--json", "db", "migrate", "--plan"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["status"][0]["pending"] == "1"
    assert data["skipped_chains"] == []


def test_migrate_up_to_date_reports_nothing_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _apply(entries: object) -> list[AppliedMigration]:
        return []

    monkeypatch.setattr(db_migrations, "apply_migrations", _apply)

    result = CliRunner().invoke(app_module.app, ["db", "migrate"])

    assert result.exit_code == 0, result.output
    assert "up to date" in result.output


def test_migrate_plan_shows_pending_without_applying(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _status_fn(entries: object) -> list[ComponentStatus]:
        return [_status("skeleton", applied=(1,), pending=(_script(2, "add_thing"),))]

    async def _forbidden_apply(entries: object) -> list[AppliedMigration]:
        raise AssertionError("--plan must not apply anything")

    monkeypatch.setattr(db_migrations, "migration_status", _status_fn)
    monkeypatch.setattr(db_migrations, "apply_migrations", _forbidden_apply)

    result = CliRunner().invoke(app_module.app, ["db", "migrate", "--plan"])

    assert result.exit_code == 0, result.output
    assert "1 pending migration(s)" in result.output
    assert "nothing applied (--plan)" in result.output


@pytest.mark.parametrize("command", [["migrate"], ["migrate", "--plan"], ["status"]])
def test_a_failed_connect_names_the_database_that_is_down(monkeypatch: pytest.MonkeyPatch, command: list[str]) -> None:
    # Two databases, the second one down: the line names that one, credential-free.
    _one_installed_widget(monkeypatch)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_HOST", "main-host")
    monkeypatch.setenv("TAI_DB_BINDING_TAI42_SKELETON", "notesdb")
    monkeypatch.setenv("TAI_DATABASE_NOTESDB_PG_HOST", "notes-host")
    monkeypatch.setenv("TAI_DATABASE_NOTESDB_PG_DB", "notes")
    monkeypatch.setenv("TAI_DATABASE_NOTESDB_PG_PASSWORD", "s3cr3t")
    connected = install_migration_connections(
        monkeypatch, down={"notes-host": psycopg.OperationalError("connection refused")}
    )

    result = CliRunner().invoke(app_module.app, ["db", *command])

    assert result.exit_code == 1
    assert connected == ["main-host"]
    assert result.output == (
        "Error: could not connect to Postgres database 'notesdb' at notes-host:5432/notes: connection refused\n"
    )


def _closed_loopback_port() -> int:
    """A loopback port nothing listens on — a connect to it is refused at once."""
    import socket

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def test_migrate_surfaces_the_real_connect_error_from_a_closed_port(monkeypatch: pytest.MonkeyPatch) -> None:
    # A refused connect is reported cleanly and credential-free, exit 1.
    from tai42_skeleton.db.discovery import discover_all_migration_chains

    port = _closed_loopback_port()
    monkeypatch.setattr(db_migrations, "discover_all_migration_chains", discover_all_migration_chains)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_HOST", "127.0.0.1")
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PORT", str(port))
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_DB", "tai")
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "s3cr3t-probe-pw")
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_CONNECT_TIMEOUT", "2")

    result = CliRunner().invoke(app_module.app, ["db", "migrate"])

    assert result.exit_code == 1
    assert f"could not connect to Postgres database 'default' at 127.0.0.1:{port}/tai" in result.output
    # The real connection is refused, not a pool timeout, and the password never surfaces.
    assert "s3cr3t-probe-pw" not in result.output


def test_migrate_clean_on_unconfigured_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(entries: object) -> list[AppliedMigration]:
        raise DatabaseNotConfiguredError("database 'default' is not configured: set TAI_DATABASE_DEFAULT_PG_PASSWORD.")

    monkeypatch.setattr(db_migrations, "apply_migrations", _boom)

    result = CliRunner().invoke(app_module.app, ["db", "migrate"])

    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "is not configured: set TAI_DATABASE_DEFAULT_PG_PASSWORD" in result.output


def _use_real_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    # Undo the autouse chain-discovery stub so the real registry runs: a half-set
    # admin identity is raised EAGERLY from discovery (through the skeleton entry's
    # migrator-settings resolve), before any status/apply fake.
    from tai42_skeleton.db.discovery import discover_all_migration_chains

    monkeypatch.setattr(db_migrations, "discover_all_migration_chains", discover_all_migration_chains)
    monkeypatch.delenv("TAI_DB_BINDING_SKELETON", raising=False)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_ADMIN_USER", "migrator")
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_ADMIN_PASSWORD", raising=False)


def test_migrate_clean_on_half_set_admin_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    # Admin user set, admin password unset: the kit's half-set-admin error escapes
    # discovery and must render as a clean, credential-free failure — never a traceback.
    _use_real_discovery(monkeypatch)

    result = CliRunner().invoke(app_module.app, ["db", "migrate"])

    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "half-set admin identity" in result.output
    assert "Traceback" not in result.output


def test_status_clean_on_half_set_admin_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_real_discovery(monkeypatch)

    result = CliRunner().invoke(app_module.app, ["db", "status"])

    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "half-set admin identity" in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("command", [["migrate"], ["migrate", "--plan"], ["status"]])
def test_an_unset_database_host_is_one_error_line_naming_it(
    monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    # A database is configured by its password alone, so the unset host is refused at the connection.
    _use_real_discovery(monkeypatch)
    for name in ("TAI_DATABASE_DEFAULT_PG_ADMIN_USER", "TAI_DATABASE_DEFAULT_PG_HOST"):
        monkeypatch.delenv(name, raising=False)

    result = CliRunner().invoke(app_module.app, ["db", *command])

    assert result.exit_code == 1
    assert result.output == ("Error: the Postgres connection is not configured: set TAI_DATABASE_DEFAULT_PG_HOST.\n")


def test_migrate_loud_on_rewritten_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(entries: object) -> list[AppliedMigration]:
        raise ChecksumMismatchError("component 'skeleton' version 1 ('baseline') was applied with a different checksum")

    monkeypatch.setattr(db_migrations, "apply_migrations", _boom)

    result = CliRunner().invoke(app_module.app, ["db", "migrate"])

    assert result.exit_code == 1
    assert "the chain has been rewritten" in result.output or "different checksum" in result.output


# --- status ---------------------------------------------------------------


def test_status_clean_exits_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _status_fn(entries: object) -> list[ComponentStatus]:
        return [_status("skeleton", applied=(1,))]

    monkeypatch.setattr(db_migrations, "migration_status", _status_fn)

    result = CliRunner().invoke(app_module.app, ["db", "status"])

    assert result.exit_code == 0, result.output
    assert "up-to-date" in result.output


def test_status_out_of_date_exits_non_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _status_fn(entries: object) -> list[ComponentStatus]:
        return [_status("skeleton", applied=(1,), pending=(_script(2, "add_thing"),))]

    monkeypatch.setattr(db_migrations, "migration_status", _status_fn)

    result = CliRunner().invoke(app_module.app, ["db", "status"])

    assert result.exit_code == 1
    assert "OUT OF DATE" in result.output


@pytest.mark.parametrize("command", [["migrate", "--plan"], ["status"]])
def test_every_pending_migration_is_named(monkeypatch: pytest.MonkeyPatch, command: list[str]) -> None:
    import json

    async def _status_fn(entries: object) -> list[ComponentStatus]:
        return [_status("skeleton", applied=(1,), pending=(_script(2, "add_thing"), _script(3, "drop_thing")))]

    monkeypatch.setattr(db_migrations, "migration_status", _status_fn)

    table = CliRunner().invoke(app_module.app, ["db", *command])
    record = json.loads(CliRunner().invoke(app_module.app, ["--json", "db", *command]).output)["status"][0]

    assert "2 (0002_add_thing.sql, 0003_drop_thing.sql)" in table.output
    assert record["pending"] == "2"
    assert record["pending_migrations"] == ["0002_add_thing.sql", "0003_drop_thing.sql"]


def test_status_json_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    async def _status_fn(entries: object) -> list[ComponentStatus]:
        return [_status("skeleton", applied=(1,))]

    monkeypatch.setattr(db_migrations, "migration_status", _status_fn)

    result = CliRunner().invoke(app_module.app, ["--json", "db", "status"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["status"][0]["component"] == "skeleton"
    assert data["skipped_chains"] == []


# --- installed plugin chains ----------------------------------------------


def _widget_spec(**overrides: object):
    """A chain-declaring spec whose package is the installed ``tai42-skeleton`` distribution.

    Its chain resolves against a real installed package (the distribution's own
    ``sql/migrations``) with no live plugin install."""
    from tai42_contract.plugins import PluginSpec

    return PluginSpec.model_validate(
        {
            "spec_version": 1,
            "namespace": "tai42",
            "name": "widget",
            "package": "tai42-skeleton",
            "version": "1.0.0",
            "description": "A test plugin",
            "license": "Apache-2.0",
            "contract": ">=0.1,<1.0",
            "categories": ["dev"],
            "provides": [{"kind": "tool", "name": "w", "module": "w.m", "description": "d"}],
            "migrations": "sql/migrations",
            **overrides,
        }
    )


def _wire_installed_chain(monkeypatch: pytest.MonkeyPatch, installed) -> None:
    """Real chain discovery over a fixed installed-plugin scan.

    ``installed`` stands in for the scan of the installed distributions, returning the
    located specs (no distribution is unlocatable). The password-only
    database config lets the migrator identity resolve without a connection; only each
    test's PG-touching runner (``migration_status`` / ``apply_migrations``) is stubbed."""
    from tai42_skeleton.db import discovery as db_discovery
    from tai42_skeleton.db.discovery import discover_all_migration_chains

    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    monkeypatch.setattr(db_migrations, "discover_all_migration_chains", discover_all_migration_chains)
    monkeypatch.setattr(db_discovery, "installed_plugin_specs", lambda reads: (installed(), []))


def _one_installed_widget(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> None:
    import importlib.resources

    root = importlib.resources.files("tai42_skeleton")
    _wire_installed_chain(monkeypatch, lambda: [(_widget_spec(**overrides), root)])


def test_migrate_applies_installed_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    # A chain-declaring installed plugin is discovered and applied by migrate, whether or
    # not any manifest loads it.
    _one_installed_widget(monkeypatch)
    applied: list[str] = []

    async def _apply(entries: object) -> list[AppliedMigration]:
        applied.extend(entry.component for entry in cast("list", entries))
        return []

    monkeypatch.setattr(db_migrations, "apply_migrations", _apply)

    result = CliRunner().invoke(app_module.app, ["db", "migrate"])

    assert result.exit_code == 0, result.output
    assert applied == ["skeleton", "states", "tai42-skeleton"]


class _StoredSettings:
    """A config manager that stores ``env`` and no manifest."""

    def __init__(self, env: dict[str, str]) -> None:
        self._env = env

    def read_env(self) -> dict[str, str]:
        return self._env

    def read_manifest(self) -> dict:
        raise FileNotFoundError("no manifest")


@pytest.mark.parametrize("command", [["migrate"], ["migrate", "--plan"], ["status"]])
def test_a_database_kept_only_in_the_stored_settings_is_read(
    monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    from tai42_skeleton.app import applied_env

    _one_installed_widget(monkeypatch)
    monkeypatch.setattr(applied_env, "_loaded_env_keys", set())
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD")
    stored = _StoredSettings({"TAI_DATABASE_DEFAULT_PG_HOST": "stored-host", "TAI_DATABASE_DEFAULT_PG_PASSWORD": "pw"})
    monkeypatch.setattr(ConfigManagerFactory, "create", lambda: stored)
    hosts: list[str | None] = []

    async def _apply(entries: object) -> list[AppliedMigration]:
        hosts.extend(entry.settings.pg_host for entry in cast("list[MigrationEntry]", entries))
        return []

    async def _status_fn(entries: object) -> list[ComponentStatus]:
        await _apply(entries)
        return [_status(entry.component, applied=(1,)) for entry in cast("list[MigrationEntry]", entries)]

    monkeypatch.setattr(db_migrations, "apply_migrations", _apply)
    monkeypatch.setattr(db_migrations, "migration_status", _status_fn)

    result = CliRunner().invoke(app_module.app, ["db", *command])

    assert result.exit_code == 0, result.output
    assert hosts == ["stored-host"] * 3


def test_an_absent_config_provider_is_one_error_line(monkeypatch: pytest.MonkeyPatch) -> None:
    def _absent() -> object:
        raise ImportError("config mode 'vault' needs the 'tai42_config_vault' provider (install tai42-config-vault)")

    monkeypatch.setattr(ConfigManagerFactory, "create", _absent)

    result = CliRunner().invoke(app_module.app, ["db", "status"])

    assert result.exit_code == 1
    assert result.output == (
        "Error: config mode 'vault' needs the 'tai42_config_vault' provider (install tai42-config-vault)\n"
    )


class _ProviderError(Exception):
    """An error class of a config provider's own."""


@pytest.mark.parametrize("command", [["migrate"], ["migrate", "--plan"], ["status"]])
@pytest.mark.parametrize("fault", [PermissionError(13, "Permission denied", "store/.env"), _ProviderError("no answer")])
def test_stored_settings_that_cannot_be_read_are_one_error_line(
    monkeypatch: pytest.MonkeyPatch, command: list[str], fault: Exception
) -> None:
    class _Unreadable:
        def read_env(self) -> dict[str, str]:
            raise fault

    monkeypatch.setattr(ConfigManagerFactory, "create", _Unreadable)

    result = CliRunner().invoke(app_module.app, ["db", *command])

    assert result.exit_code == 1
    assert result.output == f"Error: {fault}\n"


def test_a_manifest_file_that_cannot_be_read_is_one_error_line(monkeypatch: pytest.MonkeyPatch) -> None:
    def _discovery() -> MigrationChainDiscovery:
        raise PermissionError(13, "Permission denied", "manifest.yml")

    monkeypatch.setattr(db_migrations, "discover_all_migration_chains", _discovery)

    result = CliRunner().invoke(app_module.app, ["db", "status"])

    assert result.exit_code == 1
    assert result.output == "Error: [Errno 13] Permission denied: 'manifest.yml'\n"


def test_migrate_on_a_platform_with_no_database_applies_a_plugin_with_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    # The platform's chains and the second plugin sit on the unconfigured default database:
    # they are left out and named, and the first plugin is applied all the same.
    import importlib.resources

    root = importlib.resources.files("tai42_skeleton")
    specs = [(_widget_spec(), root), (_widget_spec(name="second", package="tai42-second"), root)]
    _wire_installed_chain(monkeypatch, lambda: specs)
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD")
    monkeypatch.setenv("TAI_DB_BINDING_TAI42_SKELETON", "notesdb")
    monkeypatch.setenv("TAI_DATABASE_NOTESDB_PG_PASSWORD", "secret")
    applied: list[str] = []

    async def _apply(entries: object) -> list[AppliedMigration]:
        applied.extend(entry.component for entry in cast("list", entries))
        return []

    monkeypatch.setattr(db_migrations, "apply_migrations", _apply)

    result = CliRunner().invoke(app_module.app, ["db", "migrate"])

    assert result.exit_code == 0, result.output
    assert applied == ["tai42-skeleton"]
    for component in ("skeleton", "states", "tai42-second"):
        assert f"the {component!r} component is off — its database 'default' is not configured" in result.output


def test_migrate_refuses_an_override_bound_to_an_unconfigured_database(monkeypatch: pytest.MonkeyPatch) -> None:
    _one_installed_widget(monkeypatch, migrations_component="acme_alerts")
    monkeypatch.setenv("TAI_DB_BINDING_ACME_ALERTS", "alertsdb")

    result = CliRunner().invoke(app_module.app, ["db", "migrate"])

    assert result.exit_code == 1
    assert "TAI_DATABASE_ALERTSDB_PG_PASSWORD" in result.output
    assert "Traceback" not in result.output


def test_status_gate_nonzero_for_installed_pending_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    # A pending installed chain makes ``tai db status`` exit non-zero and names the
    # component, so a deployment that would boot-gate the chain never passes the
    # pre-deploy gate green.
    _one_installed_widget(monkeypatch)

    async def _status_fn(entries: object) -> list[ComponentStatus]:
        return [
            _status(
                entry.component,
                applied=() if entry.component == "tai42-skeleton" else (1,),
                pending=(_script(1, "baseline"),) if entry.component == "tai42-skeleton" else (),
            )
            for entry in cast("list", entries)
        ]

    monkeypatch.setattr(db_migrations, "migration_status", _status_fn)

    result = CliRunner().invoke(app_module.app, ["db", "status"])

    assert result.exit_code == 1, result.output
    assert "tai42-skeleton" in result.output


def test_status_json_lists_installed_component(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    _one_installed_widget(monkeypatch)

    async def _status_fn(entries: object) -> list[ComponentStatus]:
        return [_status(entry.component, applied=(1,)) for entry in cast("list", entries)]

    monkeypatch.setattr(db_migrations, "migration_status", _status_fn)

    result = CliRunner().invoke(app_module.app, ["--json", "db", "status"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert [row["component"] for row in data["status"]] == ["skeleton", "states", "tai42-skeleton"]


def test_status_malformed_installed_spec_is_clean_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    # An installed distribution packaging an invalid plugin spec is a real error, never
    # skipped: discovery raises MigrationDiscoveryError, which the CLI seam maps to a
    # clean, credential-free non-zero, never a false green and never a raw traceback.
    from tai42_kit.db import MigrationDiscoveryError

    def _malformed() -> list:
        raise MigrationDiscoveryError("invalid plugin spec packaged in distribution 'tai42-widget' at /x: bad")

    _wire_installed_chain(monkeypatch, _malformed)

    async def _forbidden_status(entries: object) -> list[ComponentStatus]:
        raise AssertionError("status must not run after a discovery error")

    monkeypatch.setattr(db_migrations, "migration_status", _forbidden_status)

    result = CliRunner().invoke(app_module.app, ["db", "status"])

    assert result.exit_code == 1, result.output
    assert "Error:" in result.output
    assert "invalid plugin spec packaged in distribution 'tai42-widget'" in result.output
    assert "Traceback" not in result.output


def test_migrate_malformed_installed_spec_applies_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    # Discovery runs before any apply, so a malformed installed spec refuses migrate
    # before a single migration lands.
    from tai42_kit.db import MigrationDiscoveryError

    def _malformed() -> list:
        raise MigrationDiscoveryError("invalid plugin spec packaged in distribution 'tai42-widget' at /x: bad")

    _wire_installed_chain(monkeypatch, _malformed)

    async def _forbidden_apply(entries: object) -> list[AppliedMigration]:
        raise AssertionError("migrate must not apply after a discovery error")

    monkeypatch.setattr(db_migrations, "apply_migrations", _forbidden_apply)

    result = CliRunner().invoke(app_module.app, ["db", "migrate"])

    assert result.exit_code == 1, result.output
    assert "invalid plugin spec packaged in distribution 'tai42-widget'" in result.output
    assert "Traceback" not in result.output
