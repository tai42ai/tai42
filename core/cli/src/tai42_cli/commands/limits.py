"""``tai limits`` — the per-person settings: the four limits and the network reach.

Thin wrappers over ``/api/me/limits`` (the caller's own figures) and the admin-only
``/api/limits/{person}`` read and write. A ``<person>`` is a member id or any principal id of
a person.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

import typer

from tai42_cli.commands._common import app_context, compact, covers, emit_result, seg

app = typer.Typer(
    name="limits",
    help="Read and set the per-person limits and network reach.",
    no_args_is_help=True,
)

_PERSON_HELP = "A member id, or any principal id of the person."

#: The largest value the server admits for a limit.
_LIMIT_MAX = 2**63 - 1


@app.command("me")
@covers(("GET", "/api/me/limits"))
def my_limits(ctx: typer.Context) -> None:
    """Show your own limits in effect, with your current counts.

    Example: ``tai limits me``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/me/limits")
    emit_result(ctx_obj, data)


@app.command("get")
@covers(("GET", "/api/limits/{person}"))
def get_limits(ctx: typer.Context, person: Annotated[str, typer.Argument(help=_PERSON_HELP)]) -> None:
    """Show a person's override, the deployment defaults and the values in effect (admin only).

    Example: ``tai limits get usr-abc123``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/limits/{seg(person)}")
    emit_result(ctx_obj, data)


@app.command("set")
@covers(("PUT", "/api/limits/{person}"))
def set_limits(
    ctx: typer.Context,
    person: Annotated[str, typer.Argument(help=_PERSON_HELP)],
    max_open_sessions: Annotated[
        int | None,
        typer.Option("--max-open-sessions", min=1, max=_LIMIT_MAX, help="The most sessions the person may hold open."),
    ] = None,
    max_agents: Annotated[
        int | None,
        typer.Option("--max-agents", min=1, max=_LIMIT_MAX, help="The most agent templates the person may own."),
    ] = None,
    max_lifetime_seconds: Annotated[
        int | None,
        typer.Option(
            "--max-lifetime-seconds", min=1, max=_LIMIT_MAX, help="The longest a session may run in total, in seconds."
        ),
    ] = None,
    idle_shutdown_seconds: Annotated[
        int | None,
        typer.Option(
            "--idle-shutdown-seconds", min=1, max=_LIMIT_MAX, help="How long a session may sit idle, in seconds."
        ),
    ] = None,
    network_reach: Annotated[
        Literal["open", "tools-only", "default"] | None,
        typer.Option(
            "--network-reach",
            help="What the person's sessions reach: open, tools-only, or default to clear the override.",
        ),
    ] = None,
) -> None:
    """Set a person's override (admin only); a setting not named stays as it is.

    Example: ``tai limits set usr-abc123 --max-open-sessions 3 --network-reach tools-only``
    """
    body: dict[str, Any] = compact(
        {
            "max_open_sessions": max_open_sessions,
            "max_agents": max_agents,
            "max_lifetime_seconds": max_lifetime_seconds,
            "idle_shutdown_seconds": idle_shutdown_seconds,
        }
    )
    if network_reach is not None:
        body["network_reach"] = None if network_reach == "default" else network_reach
    if not body:
        raise typer.BadParameter("name at least one setting to set")
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(f"/api/limits/{seg(person)}", json=body)
    emit_result(ctx_obj, data)
