"""``tai doors`` — inspect the door registry.

``list`` is a thin wrapper over the authed ``GET /api/doors`` route: every door the
serving deployment declares, each declaration whole. ``export`` — the registry as
the core and every installed plugin declare it, with no server — is contributed by
the server package.
"""

from __future__ import annotations

import typer

from tai42_cli.commands._common import app_context, covers, emit_records

app = typer.Typer(
    name="doors",
    help="Inspect the door registry.",
    no_args_is_help=True,
)


@app.command("list")
@covers(("GET", "/api/doors"))
def list_doors(ctx: typer.Context) -> None:
    """List every declared door: its name, identity, thread, the runs it may start, its Studio page and its owner.

    Example: ``tai doors list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/doors")
    emit_records(ctx_obj, data, route=("GET", "/api/doors"))
