"""Run and report the discovered migration chains for ``tai db``.

Each component connects through its bound database's migrator (DDL-privileged)
identity, resolved through the central registry — distinct from the app's runtime
store roles so the migrator can own the schema. The stored settings are applied
before any database setting is read, as the server's boot applies them. A connection
failure or an unconfigured database is a clean, credential-free message and a non-zero
exit, never a raw traceback.
"""

from __future__ import annotations

import asyncio
import sys

import typer
from tai42_cli.render import print_json, render_table
from tai42_kit.db import (
    AdminIdentityIncompleteError,
    AppliedMigration,
    ComponentStatus,
    DatabaseNotConfiguredError,
    MigrationError,
    apply_migrations,
    migration_status,
)
from tai42_kit.settings import NotConfiguredError

from tai42_skeleton.app.applied_env import apply_stored_env
from tai42_skeleton.config import ConfigManagerFactory
from tai42_skeleton.db import MigrationChainDiscovery, discover_all_migration_chains
from tai42_skeleton.db.discovery import chain_skip_message, unlocatable_message
from tai42_skeleton.marketplace.environments.activate import activate_plugins_dir


def _apply_stored_settings() -> None:
    """Apply the stored settings; a config store that cannot be read is one error line and a non-zero exit."""
    try:
        apply_stored_env(ConfigManagerFactory.create())
    except Exception as exc:
        # A config provider raises error classes of its own.
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc


async def _apply() -> tuple[list[AppliedMigration], MigrationChainDiscovery]:
    """Discover every chain, then apply them in order: the skeleton baseline, ``states``, the plugins.

    Discovery reads installed metadata only, so every chain is resolved before anything is
    applied and a malformed plugin spec refuses before any migration runs. The plugin layer is
    put on ``sys.path`` before the first member runs, so a Python member imports the package
    that ships it. Returns both the applied migrations and the discovery, whose ``skipped`` and
    ``unlocatable`` are named in the report.
    """
    _apply_stored_settings()
    discovery = discover_all_migration_chains()
    activate_plugins_dir()
    return await apply_migrations(discovery.entries), discovery


async def _status() -> tuple[list[ComponentStatus], MigrationChainDiscovery]:
    _apply_stored_settings()
    discovery = discover_all_migration_chains()
    statuses = await migration_status(discovery.entries)
    return statuses, discovery


def _status_records(statuses: list[ComponentStatus]) -> list[dict[str, str | list[str]]]:
    return [
        {
            "component": status.component,
            "applied": str(len(status.applied_versions)),
            "pending": str(len(status.pending)),
            "pending_migrations": [script.filename for script in status.pending],
            "mismatches": str(len(status.mismatches)),
            "status": "up-to-date" if status.is_up_to_date else "OUT OF DATE",
        }
        for status in statuses
    ]


def _pending_cell(status: ComponentStatus) -> str:
    """The number of pending migrations, then each one's file name."""
    if not status.pending:
        return "0"
    return f"{len(status.pending)} ({', '.join(script.filename for script in status.pending)})"


def _discovery_records(discovery: MigrationChainDiscovery) -> dict[str, list[dict[str, str]]]:
    """The JSON keys naming every off component and every installed distribution whose packages cannot be enumerated."""
    return {
        "skipped_chains": [{"component": skip.component} for skip in discovery.skipped],
        "unlocatable": [
            {"distribution": item.distribution, "reason": unlocatable_message(item)} for item in discovery.unlocatable
        ],
    }


def _echo_discovery_notes(discovery: MigrationChainDiscovery) -> None:
    """One line per off component, then one per installed distribution whose packages cannot be enumerated."""
    for skip in discovery.skipped:
        typer.echo(chain_skip_message(skip))
    for item in discovery.unlocatable:
        typer.echo(unlocatable_message(item))


def _emit_status(statuses: list[ComponentStatus], discovery: MigrationChainDiscovery, *, json_output: bool) -> None:
    records = _status_records(statuses)
    if json_output:
        print_json({"status": records, **_discovery_records(discovery)})
    else:
        rows = [{**record, "pending": _pending_cell(status)} for record, status in zip(records, statuses, strict=True)]
        typer.echo(render_table(rows, ["component", "applied", "pending", "mismatches", "status"]))
        _echo_discovery_notes(discovery)


def _run(coro):  # type: ignore[no-untyped-def]
    """Run a migration coroutine, mapping the kit's connection and chain faults to clean CLI failures.

    A connection error names the credential-free database it was for; an unset setting, the registry's
    not-configured and half-set-admin-identity errors, the chain-integrity errors and a file that
    cannot be read surface their own actionable messages; all exit non-zero without a traceback. A
    malformed installed plugin spec or an unreadable installed metadata file is a
    :class:`~tai42_kit.db.MigrationDiscoveryError` (a :class:`~tai42_kit.db.MigrationError`, caught
    below) naming the distribution, so it maps here to the same clean credential-free non-zero.
    """
    import psycopg

    try:
        return asyncio.run(coro)
    except (
        psycopg.Error,
        DatabaseNotConfiguredError,
        AdminIdentityIncompleteError,
        NotConfiguredError,
        ValueError,
        MigrationError,
        ImportError,
        OSError,
    ) as exc:
        # What a step printed comes before the error where both streams are read as one text.
        sys.stdout.flush()
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc


def emit_plan(*, json_output: bool) -> None:
    """Report what ``migrate`` WOULD apply, every off component's chain and every unlocatable install, without applying.

    An off component is a valid state: it is named, so the plan
    is honest that its chain will not run, and the exit stays zero. An installed distribution
    whose packages cannot be enumerated is named the same way.
    """
    statuses, discovery = _run(_status())
    pending_total = sum(len(status.pending) for status in statuses)
    if json_output:
        _emit_status(statuses, discovery, json_output=True)
    else:
        _emit_status(statuses, discovery, json_output=False)
        typer.echo(
            f"{pending_total} pending migration(s) across {len(statuses)} component(s) — nothing applied (--plan)."
        )


def emit_applied(*, json_output: bool) -> None:
    """Apply every pending migration, report what ran, then name every off component and unlocatable install.

    An off component is a valid state: its chain is not applied,
    the line naming it follows the report, and the exit stays zero. An installed distribution
    whose packages cannot be enumerated is named after it, the exit unchanged.
    """
    applied, discovery = _run(_apply())
    if json_output:
        applied_records = [
            {"component": item.component, "version": item.version, "name": item.name} for item in applied
        ]
        print_json({"applied": applied_records, **_discovery_records(discovery)})
        return
    if applied:
        for item in applied:
            typer.echo(f"Applied {item.component} {item.version:04d}_{item.name}.")
        typer.echo(f"Applied {len(applied)} migration(s).")
    else:
        typer.echo("Schema is up to date — no migrations to apply.")
    _echo_discovery_notes(discovery)


def emit_status(*, json_output: bool) -> bool:
    """Report each component's applied / pending / checksum verdict; whether every component is up to date."""
    statuses, discovery = _run(_status())
    _emit_status(statuses, discovery, json_output=json_output)
    return all(status.is_up_to_date for status in statuses)
