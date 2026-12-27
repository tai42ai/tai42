"""``tai db`` — apply and inspect database migrations.

``migrate`` applies every pending migration across every discovered component (the
skeleton chains plus the chain of every installed plugin that declares one, in the
environment, the plugin layer or its own server environment, whether or not the manifest
loads it, and of every plugin the persisted manifest loads) through the kit migration
runner; ``--plan`` prints what WOULD be applied and changes nothing.
``status`` reports each component's applied / pending / checksum verdict. Both name every
pending migration, and both read the database settings as the server does, the stored
settings included. Every command names each component that is off (a plugin's override
binding unset, or a database that is not configured) and each installed
distribution whose packages no installed metadata records (an editable install served by
an import hook) and the manifest does not load; neither changes the exit code.

The commands are mounted every time the ``tai`` CLI is built, so the migration run and its
report (:mod:`tai42_skeleton.cli.native.db_migrations`) are imported by each command body when it runs.
"""

from __future__ import annotations

import typer
from tai42_cli import app_context

app = typer.Typer(
    name="db",
    help="Apply and inspect database migrations.",
    no_args_is_help=True,
)


@app.command("migrate")
def migrate_command(
    ctx: typer.Context,
    plan: bool = typer.Option(False, "--plan", help="Show pending migrations without applying them."),
) -> None:
    """Apply every pending migration across all discovered components.

    Discovery covers the skeleton chains plus the chain of every installed plugin that
    declares one, in the environment, the plugin layer or its own server environment,
    whether or not the manifest loads it, and of every plugin the persisted manifest loads.
    The database settings are read as the server reads them, the stored settings included.
    ``--plan`` names each migration that would be applied and changes nothing. Idempotent:
    with nothing pending it reports so and exits 0. A component whose database is not
    configured, or a plugin component whose override binding is unset, is off: its chain is
    not applied, a line names it, and the exit stays 0. An installed distribution whose
    packages no installed metadata records (an editable install served by an import hook) is
    named by a line too unless the manifest loads it, the exit unchanged. Loud on a
    connection failure, which names the database, a plugin component bound to a database
    that is not configured, a failed migration, a rewritten (checksum-mismatched) chain, a
    database ahead of this version, an invalid manifest, unreadable installed metadata, or a
    malformed installed plugin spec; a spec unreadable because its plugin is built for
    another contract is named by the contract range the plugin declares.
    """
    from tai42_skeleton.cli.native.db_migrations import emit_applied, emit_plan

    json_output = app_context(ctx).json_output
    if plan:
        emit_plan(json_output=json_output)
    else:
        emit_applied(json_output=json_output)


@app.command("status")
def status_command(ctx: typer.Context) -> None:
    """Report each component's applied / pending / checksum verdict.

    Reports every discovered component: the skeleton chains plus the chain of every
    installed plugin that declares one, in the environment, the plugin layer or its own
    server environment, whether or not the manifest loads it, and of every plugin the
    persisted manifest loads, and names each pending migration. The database settings are
    read as the server reads them, the stored settings included. Exits non-zero when any
    component has pending migrations, a checksum mismatch or a database ahead of this
    version, so it doubles as a CI / pre-deploy gate. A component whose database is not
    configured, or a plugin component whose override binding is unset, is off, a valid
    state: a line names it and it does not fail the gate; an installed distribution whose
    packages cannot be enumerated and the manifest does not load is named the same way. Loud
    on a connection failure, which names the database, a plugin component bound to a
    database that is not configured, an invalid manifest, unreadable installed metadata, or
    a malformed installed plugin spec, named as ``migrate`` names it.
    """
    from tai42_skeleton.cli.native.db_migrations import emit_status

    if not emit_status(json_output=app_context(ctx).json_output):
        raise typer.Exit(1)
