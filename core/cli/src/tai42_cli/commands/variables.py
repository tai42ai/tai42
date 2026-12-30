"""``tai variables`` — keep the named values your code tools read, and share them.

Thin wrappers over the authed ``/api/variables`` routes.
"""

from __future__ import annotations

from typing import Annotated, Any

import typer

from tai42_cli.client import ApiClient, NotFoundError
from tai42_cli.commands._common import (
    app_context,
    covers,
    emit_records,
    emit_result,
    read_file_or_stdin,
    seg,
)
from tai42_cli.commands._sharing import register_sharing_commands
from tai42_cli.render import write_text

app = typer.Typer(
    name="variables",
    help="Keep and share the variables your code tools read by name.",
    no_args_is_help=True,
)

_VariableName = Annotated[str, typer.Argument(help="Variable name.")]


@app.command("list")
@covers(("GET", "/api/variables"))
def list_variables(ctx: typer.Context) -> None:
    """List the variables in your reach, a secret one without its value.

    Example: ``tai variables list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/variables")
    emit_records(ctx_obj, data, route=("GET", "/api/variables"))


@app.command("get")
@covers(("GET", "/api/variables/{name}"))
def get_variable(ctx: typer.Context, name: _VariableName) -> None:
    """Show a variable: a plain one with its value, a secret one without it.

    Example: ``tai variables get API_KEY``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/variables/{seg(name)}")
    emit_result(ctx_obj, data if ctx_obj.json_output else _shown(data))


def _shown(view: dict[str, Any]) -> dict[str, Any]:
    """The view's fields as a person reads them: the value where it is served, or that there is none."""
    fields = {key: value for key, value in view.items() if key != "has_value"}
    if not view["has_value"]:
        fields["value"] = "has no value"
    elif view["secret"]:
        del fields["value"]
    return fields


@app.command("set")
@covers(("PUT", "/api/variables/{name}"), ("POST", "/api/variables"))
def set_variable(
    ctx: typer.Context,
    name: Annotated[
        str,
        typer.Argument(
            help="Variable name: upper-case letters, digits and underscores, a letter first. It never changes."
        ),
    ],
    stdin: Annotated[str | None, typer.Argument(metavar="[-]", help="'-' reads the value from stdin.")] = None,
    value: Annotated[
        str | None,
        typer.Option("--value", help="The value. A value on the command line leaks via ps and shell history."),
    ] = None,
    value_file: Annotated[
        str | None, typer.Option("--value-file", help="Read the value from a file, its text as it is.")
    ] = None,
    secret: Annotated[
        bool, typer.Option("--secret", help="Create the variable encrypted, its value never shown again.")
    ] = False,
) -> None:
    """Create a variable, or replace the value of one you own.

    Example: ``tai variables set REGION --value north``

    Example: ``tai variables set API_KEY --secret --value-file key.txt``
    """
    ctx_obj = app_context(ctx)
    text = _value_text(stdin, value, value_file)
    with ctx_obj.client() as client:
        done, data = _write(client, name, text, secret=secret)
    if ctx_obj.json_output:
        emit_result(ctx_obj, data)
    else:
        write_text(f"{done} {name}")


def _value_text(stdin: str | None, value: str | None, value_file: str | None) -> str:
    """The value's text as it is, from the one source given."""
    if stdin not in (None, "-"):
        # The word is not repeated: it may be a secret value typed in the wrong place.
        raise typer.BadParameter("only '-' may follow the name; pass a value with --value or --value-file")
    if sum(source is not None for source in (stdin, value, value_file)) != 1:
        raise typer.BadParameter("give the value through exactly one of --value, --value-file or -")
    if value is not None:
        return value
    if value_file is not None:
        return read_file_or_stdin(value_file, param_hint="--value-file")
    return read_file_or_stdin("-", param_hint="-")


def _write(client: ApiClient, name: str, text: str, *, secret: bool) -> tuple[str, Any]:
    """Replace the caller's own variable, or create it; ``secret`` is a create's alone.

    Answers the word for what was done and the server's answer.
    """
    if not secret:
        try:
            return "Replaced", client.put(f"/api/variables/{seg(name)}", json={"value": text})
        except NotFoundError:
            pass
    return "Created", client.post("/api/variables", json={"name": name, "value": text, "secret": secret})


@app.command("delete")
@covers(("DELETE", "/api/variables/{name}"))
def delete_variable(ctx: typer.Context, name: _VariableName) -> None:
    """Delete a variable; a code tool that reads it fails at its next call.

    Example: ``tai variables delete API_KEY``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/variables/{seg(name)}")
    emit_result(ctx_obj, data)


register_sharing_commands(
    app,
    group="variables",
    noun_with_article="a variable",
    path="/api/variables/{name}",
    argument_help="Variable name.",
)
