"""``tai ownership`` — the administrator's existence view of the team things and its three acts.

Thin wrappers over the admin-only ``/api/ownership/team-things`` routes. A ``<kind>`` is a
registered team-thing kind's key as a view row shows it; a ``<name>`` the key the kind's own
routes address the record by.
"""

from __future__ import annotations

import shlex
from typing import Annotated, Any

import typer

from tai42_cli.commands._common import app_context, compact, covers, emit_records, emit_result, seg, subpath
from tai42_cli.render import strip_control

app = typer.Typer(
    name="ownership",
    help="See the team things an administrator may act on, and transfer, disable or enable one.",
    no_args_is_help=True,
)

_KIND_HELP = "The registered team-thing kind's key, as a row of the view shows it."
_NAME_HELP = "The record's name, the key the kind's own routes address it by."


def _act_path(kind: str, name: str, act: str) -> str:
    return f"/api/ownership/team-things/{seg(kind)}/{subpath(name)}/{act}"


@app.command("team-things")
@covers(("GET", "/api/ownership/team-things"))
def list_team_things(
    ctx: typer.Context,
    owner: Annotated[
        list[str] | None,
        typer.Option("--owner", help="Narrow to this principal's records; repeat for several principals."),
    ] = None,
    kind: Annotated[str | None, typer.Option("--kind", help="Narrow to one kind's records, by its key.")] = None,
    after: Annotated[
        tuple[str, str] | None,
        typer.Option("--after", metavar="KIND NAME", help="The previous page's next: its kind key and name."),
    ] = None,
) -> None:
    """List one page of the team things you may act on as an administrator (admin only).

    Another principal's private or disabled records and your own disabled ones, in kind then
    name order; each row names the record, its kind, its owner and whether it is enabled.

    Example: ``tai ownership team-things --owner usr-abc123 --after presets weekly``
    """
    params: dict[str, Any] = compact({"owner": owner or None, "kind": kind})
    if after is not None:
        params["after_kind"], params["after_name"] = after
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/ownership/team-things", params=params or None)
    emit_records(ctx_obj, data, ["kind", "name", "owner", "enabled"], items_key="items")
    if not ctx_obj.json_output and data["next"] is not None:
        next_page = shlex.join(strip_control(data["next"][part]) for part in ("kind", "name"))
        typer.echo(f"next: --after {next_page}")


@app.command("transfer")
@covers(("POST", "/api/ownership/team-things/{kind}/{name:path}/transfer"))
def transfer_team_thing(
    ctx: typer.Context,
    kind: Annotated[str, typer.Argument(help=_KIND_HELP)],
    name: Annotated[str, typer.Argument(help=_NAME_HELP)],
    to: Annotated[
        str | None, typer.Option("--to", help="The receiving principal, a person's; you when not given.")
    ] = None,
) -> None:
    """Transfer another maker's private or disabled team thing (admin only); its former owner is told.

    Example: ``tai ownership transfer presets weekly --to usr-abc123``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(_act_path(kind, name, "transfer"), json=compact({"to": to}))
    emit_result(ctx_obj, data)


@app.command("disable")
@covers(("POST", "/api/ownership/team-things/{kind}/{name:path}/disable"))
def disable_team_thing(
    ctx: typer.Context,
    kind: Annotated[str, typer.Argument(help=_KIND_HELP)],
    name: Annotated[str, typer.Argument(help=_NAME_HELP)],
) -> None:
    """Disable another maker's private or disabled team thing (admin only): nobody may use it until enabled.

    Example: ``tai ownership disable presets weekly``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(_act_path(kind, name, "disable"))
    emit_result(ctx_obj, data)


@app.command("enable")
@covers(("POST", "/api/ownership/team-things/{kind}/{name:path}/enable"))
def enable_team_thing(
    ctx: typer.Context,
    kind: Annotated[str, typer.Argument(help=_KIND_HELP)],
    name: Annotated[str, typer.Argument(help=_NAME_HELP)],
) -> None:
    """Enable a disabled team thing the view lists, another maker's or your own (admin only).

    Example: ``tai ownership enable presets weekly``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(_act_path(kind, name, "enable"))
    emit_result(ctx_obj, data)
