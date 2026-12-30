"""``tai scopes`` — manage access-control scopes.

Thin wrappers over the authed ``/api/auth/scopes*`` routes.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any

import typer

from tai42_cli.commands._common import app_context, covers, emit_records, emit_result, seg
from tai42_cli.context import AppContext
from tai42_cli.render import write_text

app = typer.Typer(
    name="scopes",
    help="Manage access-control scopes.",
    no_args_is_help=True,
)


def _emit_route_write(ctx_obj: AppContext, data: Mapping[str, Any]) -> None:
    """Render a route write's answer, honoring ``--json``: its table, then the scope it emptied on a line of its own."""
    emit_result(ctx_obj, data)
    if not ctx_obj.json_output and data["emptied_scope"] is not None:
        write_text(
            f"Scope '{data['emptied_scope']}' has no address left and was removed from {data['rewritten_keys']} key(s)."
        )


@app.command("list")
@covers(("GET", "/api/auth/scopes"))
def list_scopes(ctx: typer.Context) -> None:
    """List every non-public route mapping as ``{url: scope_id}``.

    Example: ``tai scopes list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/auth/scopes")
    emit_result(ctx_obj, data)


@app.command("add")
@covers(("POST", "/api/auth/scopes"))
def add_scope_url(
    ctx: typer.Context,
    scope_id: Annotated[str, typer.Argument(help="Scope id.")],
    url: Annotated[str, typer.Argument(help="URL to map into the scope.")],
    pattern: Annotated[str | None, typer.Option("--pattern", help="Optional dynamic match pattern.")] = None,
) -> None:
    """Map a URL to a scope (optionally with a dynamic match pattern).

    A URL mapped again leaves its old scope and keeps no pattern it had unless ``--pattern`` gives one; a scope left
    with no URL is removed from every key that holds it.

    Example: ``tai scopes add read /api/tools``
    """
    ctx_obj = app_context(ctx)
    body: dict = {"scope_id": scope_id, "url": url}
    if pattern is not None:
        body["pattern"] = pattern
    with ctx_obj.client() as client:
        data = client.post("/api/auth/scopes", json=body)
    _emit_route_write(ctx_obj, data)


@app.command("remove-url")
@covers(("DELETE", "/api/auth/scopes/urls"))
def remove_scope_url(
    ctx: typer.Context, url: Annotated[str, typer.Argument(help="URL to unmap from every scope.")]
) -> None:
    """Remove a URL from every scope that references it.

    A scope left with no URL is removed from every key that holds it.

    Example: ``tai scopes remove-url /api/tools``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.request("DELETE", "/api/auth/scopes/urls", json={"url": url})
    _emit_route_write(ctx_obj, data)


@app.command("delete")
@covers(("DELETE", "/api/auth/scopes/{scope_id}"))
def delete_scope(ctx: typer.Context, scope_id: Annotated[str, typer.Argument(help="Scope id.")]) -> None:
    """Delete a scope: its URLs are unmapped and the scope is removed from every key that holds it.

    Example: ``tai scopes delete read``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/auth/scopes/{seg(scope_id)}")
    emit_result(ctx_obj, data)


@app.command("routes")
@covers(("GET", "/api/auth/routes"))
def list_routes(ctx: typer.Context) -> None:
    """List the app's HTTP routes with each route's scope mapping.

    A ``mapped`` of ``null`` marks an unassigned route.

    Example: ``tai scopes routes``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/auth/routes")
    emit_records(ctx_obj, data, route=("GET", "/api/auth/routes"))


@app.command("public-list")
@covers(("GET", "/api/auth/public-routes"))
def list_public_routes(ctx: typer.Context) -> None:
    """List every route pinned to the public marker.

    Example: ``tai scopes public-list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/auth/public-routes")
    emit_records(ctx_obj, data, route=("GET", "/api/auth/public-routes"))


@app.command("public-pin")
@covers(("POST", "/api/auth/public-routes"))
def pin_public_route(
    ctx: typer.Context,
    url: Annotated[str, typer.Argument(help="URL to pin public.")],
    pattern: Annotated[str | None, typer.Option("--pattern", help="Optional dynamic match pattern.")] = None,
) -> None:
    """Pin a URL public (optionally with a dynamic match pattern).

    The pin is for a route that does NOT declare itself public — an authed registered route
    an operator chooses to open (e.g. ``/metrics``), or a path a mounted app serves that the
    registry does not describe. A route declared public at registration needs no pin, and a
    pin never re-protects a declared-public route.

    A URL pinned public leaves its scope and keeps no pattern it had unless ``--pattern`` gives one; a scope left
    with no URL is removed from every key that holds it.

    Example: ``tai scopes public-pin /metrics``
    """
    ctx_obj = app_context(ctx)
    body: dict = {"url": url}
    if pattern is not None:
        body["pattern"] = pattern
    with ctx_obj.client() as client:
        data = client.post("/api/auth/public-routes", json=body)
    _emit_route_write(ctx_obj, data)


@app.command("public-unpin")
@covers(("DELETE", "/api/auth/public-routes"))
def unpin_public_route(ctx: typer.Context, url: Annotated[str, typer.Argument(help="URL to unpin.")]) -> None:
    """Unpin a public URL.

    Example: ``tai scopes public-unpin /metrics``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.request("DELETE", "/api/auth/public-routes", json={"url": url})
    emit_result(ctx_obj, data)
