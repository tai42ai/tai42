"""``tai limits`` — the per-person settings: the limits, the reaches and the grants.

Thin wrappers over ``/api/me/limits`` (the caller's own figures) and the admin-only
``/api/limits/{person}`` read and write. A ``<person>`` is a member id or any principal id of
a person.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Literal

import typer

from tai42_cli.commands._common import app_context, covers, emit_result, seg

app = typer.Typer(
    name="limits",
    help="Read and set the per-person settings: the limits, the reaches and the grants.",
    no_args_is_help=True,
)

_PERSON_HELP = "A member id, or any principal id of the person."

_LIMIT_METAVAR = "N|default"


def _counts_as_text(limits: Mapping[str, Any]) -> dict[str, Any]:
    """The figures with each counted limit, ``{limit, used}``, as ``<used> of <limit>``."""
    return {
        name: f"{figure['used']} of {figure['limit']}" if isinstance(figure, Mapping) else figure
        for name, figure in limits.items()
    }


def _limit_override(value: str, *, option: str) -> int | None:
    """The override ``value`` names: its number, or ``None`` for ``default``."""
    if value == "default":
        return None
    refusal = typer.BadParameter("must be a whole number from 1, or default", param_hint=option)
    try:
        limit = int(value)
    except ValueError as exc:
        raise refusal from exc
    if limit < 1:
        raise refusal
    return limit


def _reach_override(value: str) -> str | None:
    """The override a reach ``value`` names: the value itself, or ``None`` for ``default``."""
    return None if value == "default" else value


@app.command("me")
@covers(("GET", "/api/me/limits"))
def my_limits(ctx: typer.Context) -> None:
    """Show your own limits in effect, with your current counts.

    Example: ``tai limits me``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/me/limits")
    emit_result(ctx_obj, data if ctx_obj.json_output else _counts_as_text(data))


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
        str | None,
        typer.Option(
            "--max-open-sessions",
            metavar=_LIMIT_METAVAR,
            help="The most sessions the person may hold open, or default to clear the override.",
        ),
    ] = None,
    max_agents: Annotated[
        str | None,
        typer.Option(
            "--max-agents",
            metavar=_LIMIT_METAVAR,
            help="The most agents the person may own, or default to clear the override.",
        ),
    ] = None,
    max_lifetime_seconds: Annotated[
        str | None,
        typer.Option(
            "--max-lifetime-seconds",
            metavar=_LIMIT_METAVAR,
            help="The longest a session may run in total, in seconds, or default to clear the override.",
        ),
    ] = None,
    max_publications: Annotated[
        str | None,
        typer.Option(
            "--max-publications",
            metavar=_LIMIT_METAVAR,
            help="The most publications the person may own, or default to clear the override.",
        ),
    ] = None,
    max_apps: Annotated[
        str | None,
        typer.Option(
            "--max-apps",
            metavar=_LIMIT_METAVAR,
            help="The most published apps the person may own, or default to clear the override.",
        ),
    ] = None,
    max_publication_version_bytes: Annotated[
        str | None,
        typer.Option(
            "--max-publication-version-bytes",
            metavar=_LIMIT_METAVAR,
            help="The most bytes the files of one published version may hold, or default to clear the override.",
        ),
    ] = None,
    network_reach: Annotated[
        Literal["open", "tools-only", "default"] | None,
        typer.Option(
            "--network-reach",
            help="What the person's sessions reach: open, tools-only, or default to clear the override.",
        ),
    ] = None,
    environment_reach: Annotated[
        Literal["base", "custom", "default"] | None,
        typer.Option(
            "--environment-reach",
            help=(
                "What the person's agents may ask of their environment: custom, base, or default to clear the override."
            ),
        ),
    ] = None,
    share_with_everyone: Annotated[
        Literal["on", "off"] | None,
        typer.Option("--share-with-everyone", help="Whether the person may share a thing with the whole deployment."),
    ] = None,
    publish_not_live: Annotated[
        Literal["on", "off"] | None,
        typer.Option("--publish-not-live", help="Whether the person may publish a version without going live."),
    ] = None,
) -> None:
    r"""Set a person's override (admin only); a setting not named stays as it is.

    Example: ``tai limits set usr-abc123 --max-open-sessions 3 \
    --network-reach tools-only``
    """
    limits = {
        "max_open_sessions": max_open_sessions,
        "max_agents": max_agents,
        "max_lifetime_seconds": max_lifetime_seconds,
        "max_publications": max_publications,
        "max_apps": max_apps,
        "max_publication_version_bytes": max_publication_version_bytes,
    }
    body: dict[str, Any] = {
        name: _limit_override(value, option=f"--{name.replace('_', '-')}")
        for name, value in limits.items()
        if value is not None
    }
    reaches = {"network_reach": network_reach, "environment_reach": environment_reach}
    body.update({name: _reach_override(value) for name, value in reaches.items() if value is not None})
    grants = {"share_with_everyone": share_with_everyone, "publish_not_live": publish_not_live}
    body.update({name: value == "on" for name, value in grants.items() if value is not None})
    if not body:
        raise typer.BadParameter("name at least one setting to set")
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(f"/api/limits/{seg(person)}", json=body)
    emit_result(ctx_obj, data)
