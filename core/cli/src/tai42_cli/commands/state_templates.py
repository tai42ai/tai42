"""``tai state-templates`` — manage platform state-template documents (``/api/state-templates*``).

A state template is a reusable schema fragment plus its parameters, write regimes,
attach-time declarations and trace switch — the platform half of a template document,
attached onto a state through ``tai states attach``. The document is read from a JSON
``--data`` string, a ``--file`` path, or stdin; ``put --jq`` sends the template's jq file
beside it, the defs its jq programs call by name, and ``put --migration`` the program that
rewrites the records of the states the template is attached to. ``share`` lets others attach it
on their states.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer

from tai42_cli.commands._common import (
    app_context,
    covers,
    emit_records,
    emit_result,
    read_json_document,
    read_migration,
    read_text_file,
    seg,
)
from tai42_cli.commands._sharing import register_sharing_commands

app = typer.Typer(name="state-templates", help="Manage platform state-template documents.", no_args_is_help=True)


@app.command("list")
@covers(("GET", "/api/state-templates"))
def list_state_templates(ctx: typer.Context) -> None:
    """List the state templates in your reach."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/state-templates")
    emit_records(ctx_obj, data, route=("GET", "/api/state-templates"))


@app.command("get")
@covers(("GET", "/api/state-templates/{name}"))
def get_state_template(ctx: typer.Context, name: Annotated[str, typer.Argument(help="The template name.")]) -> None:
    """Show one state template: its document and its jq file (``null`` when it has none)."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.get(f"/api/state-templates/{seg(name)}"))


@app.command("put")
@covers(("PUT", "/api/state-templates/{name}"))
def put_state_template(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The template name.")],
    data: Annotated[str | None, typer.Option("--data", help="The template document JSON.")] = None,
    file: Annotated[Path | None, typer.Option("--file", help="A file holding the template document JSON.")] = None,
    jq: Annotated[
        Path | None,
        typer.Option(
            "--jq",
            help="The template's jq file: the defs its jq programs call by name. Without it the "
            "template carries no jq file (a replace removes the one it had).",
            dir_okay=False,
            readable=True,
        ),
    ] = None,
    replace: Annotated[bool, typer.Option("--replace", help="Overwrite an existing template of this name.")] = False,
    migration: Annotated[
        Path | None,
        typer.Option(
            "--migration",
            help="A file holding the jq program that rewrites the template's part of every record "
            "of every state it is attached to.",
        ),
    ] = None,
) -> None:
    """Create or replace a state-template document and its jq file, migrating records with ``--migration``."""
    ctx_obj = app_context(ctx)
    body: dict[str, Any] = {"document": read_json_document(data, file)}
    if jq is not None:
        body["jq"] = read_text_file(jq, param_hint="--jq")
    if migration is not None:
        body["migration"] = read_migration(migration)
    params = {"replace": "true"} if replace else None
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.put(f"/api/state-templates/{seg(name)}", json=body, params=params))


@app.command("delete")
@covers(("DELETE", "/api/state-templates/{name}"))
def delete_state_template(ctx: typer.Context, name: Annotated[str, typer.Argument(help="The template name.")]) -> None:
    """Delete a state-template document and its jq file (refused while it is attached)."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.delete(f"/api/state-templates/{seg(name)}"))


register_sharing_commands(
    app,
    group="state-templates",
    noun_with_article="a state template",
    path="/api/state-templates/{name}",
    argument_help="The template name.",
)
