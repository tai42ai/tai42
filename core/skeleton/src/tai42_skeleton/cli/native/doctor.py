"""``tai doctor`` — read-only environment health diagnostics.

The command is mounted every time the ``tai`` CLI is built, so the checks
(:mod:`tai42_skeleton.cli.native.doctor_checks`) are imported by the command body when it runs.
"""

from __future__ import annotations

import asyncio

import typer
from tai42_cli import app_context
from tai42_cli.render import print_json, render_table


def doctor(ctx: typer.Context) -> None:
    """Run read-only health diagnostics against the environment.

    Probes Python version, config mode, whether each feature that needs settings is on
    (one that is off names the settings not configured, and does not fail the check),
    Postgres connectivity, whether the schema is applied, whether each plugin
    environment matches the install store and this image, and the connector store's
    Redis (``CONNECTOR_STORE_REDIS_URL``, else ``TAI_DEFAULT_REDIS_URL``), which fails
    when neither is set; no other feature's Redis is connected to. The settings are
    read as the server reads them, the stored settings included; when those cannot be
    read, the config mode check fails and no feature or service is checked. Purely
    read-only. Credentials are redacted: connection-URL userinfo and query are masked
    and no DSN is echoed. Exits non-zero when any check fails.
    """
    from tai42_skeleton.cli.native.doctor_checks import FAIL, run_checks

    app_ctx = app_context(ctx)
    checks = asyncio.run(run_checks())
    records = [{"check": c.name, "status": c.status, "detail": c.detail} for c in checks]

    if app_ctx.json_output:
        print_json(records)
    else:
        typer.echo(render_table(records, ["check", "status", "detail"]))

    if any(c.status == FAIL for c in checks):
        raise typer.Exit(1)
