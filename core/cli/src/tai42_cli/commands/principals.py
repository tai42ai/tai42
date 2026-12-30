"""``tai principals`` — manage the deployment's principals.

Thin wrappers over the admin-only ``/api/auth/principals*`` routes: list the
principals with their roles, create a human or service principal, rename one,
change its role, disable or re-enable one, and delete one. A principal owns keys;
deleting it revokes every key it owns, and keeps or deletes the team things and
shared connections it owns, by one choice.
"""

from __future__ import annotations

from typing import Annotated

import typer
from tai42_contract.access_control import AddedPrincipalKind
from tai42_contract.accounts import OwnedChoice

from tai42_cli.commands._account_end import confirm_account_end
from tai42_cli.commands._common import (
    app_context,
    compact,
    covers,
    emit_records,
    emit_result,
    seg,
)

app = typer.Typer(
    name="principals",
    help="Manage the deployment's principals.",
    no_args_is_help=True,
)


@app.command("list")
@covers(("GET", "/api/auth/principals"))
def list_principals(ctx: typer.Context) -> None:
    """List every principal with its kind, display name, disabled state, and role.

    Example: ``tai principals list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/auth/principals")
    emit_records(ctx_obj, data, route=("GET", "/api/auth/principals"))


@app.command("create")
@covers(("POST", "/api/auth/principals"))
def create_principal(
    ctx: typer.Context,
    kind: Annotated[AddedPrincipalKind, typer.Option("--kind", help="The principal's kind.")],
    display_name: Annotated[str, typer.Option("--display-name", help="How the principal appears in listings.")],
    role: Annotated[
        str, typer.Option("--role", help="The role template the principal's keys inherit (see `tai roles`).")
    ],
    user: Annotated[
        str | None,
        typer.Option(
            "--user",
            help="The principal's id (omitted = server-minted): not '.' or '..', "
            "with no backslash or control character.",
        ),
    ] = None,
) -> None:
    r"""Create a human or service principal under a role.

    Example: ``tai principals create --kind service --display-name 'CI runner' \
    --role editor``
    """
    ctx_obj = app_context(ctx)
    body = compact({"kind": kind, "display_name": display_name, "role": role, "user_id": user})
    with ctx_obj.client() as client:
        data = client.post("/api/auth/principals", json=body)
    emit_result(ctx_obj, data)


@app.command("rename")
@covers(("PUT", "/api/auth/principals/{user_id}"))
def rename_principal(
    ctx: typer.Context,
    user: Annotated[str, typer.Argument(help="The principal's id.")],
    display_name: Annotated[str, typer.Argument(help="How the principal appears in listings.")],
) -> None:
    """Rename a principal.

    Example: ``tai principals rename svc-1 'Release runner'``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(f"/api/auth/principals/{seg(user)}", json={"display_name": display_name})
    emit_result(ctx_obj, data)


@app.command("set-role")
@covers(("PUT", "/api/auth/principals/{user_id}"))
def set_principal_role(
    ctx: typer.Context,
    user: Annotated[str, typer.Argument(help="The principal's id.")],
    role: Annotated[str, typer.Argument(help="The role its policy is written from (see `tai roles`).")],
) -> None:
    """Give a principal a role — what it and every key it holds may reach.

    Example: ``tai principals set-role svc-1 viewer``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(f"/api/auth/principals/{seg(user)}", json={"role": role})
    emit_result(ctx_obj, data)


@app.command("disable")
@covers(("PUT", "/api/auth/principals/{user_id}"))
def disable_principal(ctx: typer.Context, user: Annotated[str, typer.Argument(help="The principal's id.")]) -> None:
    """Disable a principal — its keys stop authenticating until it is re-enabled.

    Its sessions are ended and its private connections revoked. Its shared connections and team
    things pass to the administrator who disables it; nothing passes where a person disables
    themselves. Enabling it again brings none of this back.

    Example: ``tai principals disable usr-abc123``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(f"/api/auth/principals/{seg(user)}", json={"disabled": True})
    emit_result(ctx_obj, data)


@app.command("enable")
@covers(("PUT", "/api/auth/principals/{user_id}"))
def enable_principal(ctx: typer.Context, user: Annotated[str, typer.Argument(help="The principal's id.")]) -> None:
    """Re-enable a disabled principal — its keys authenticate again.

    Example: ``tai principals enable usr-abc123``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(f"/api/auth/principals/{seg(user)}", json={"disabled": False})
    emit_result(ctx_obj, data)


@app.command("delete")
@covers(
    ("GET", "/api/auth/principals"),
    ("GET", "/api/auth/principals/{user_id}/end"),
    ("DELETE", "/api/auth/principals/{user_id}"),
)
def delete_principal(
    ctx: typer.Context,
    user: Annotated[str, typer.Argument(help="The principal's id.")],
    owned: Annotated[
        OwnedChoice | None,
        typer.Option(
            "--owned",
            help="What becomes of the team things and shared connections it owns: keep passes each to you, "
            "delete removes each. Required where it owns any.",
        ),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Do not ask before the delete.")] = False,
) -> None:
    """Delete a principal — REVOKES every key it owns and drops its policy.

    First prints, on stderr, what the principal owns and what others use of it, then asks,
    unless ``--yes`` is given. Deletion is immediate and cannot be undone: each key the principal
    owns stops authenticating on its next request. List the keys with ``tai keys list`` first. A
    person an accounts provider manages is removed through ``tai auth member-actions invoke`` instead.

    Example: ``tai principals delete usr-abc123 --owned keep``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        display_names = {row["user_id"]: row["display_name"] for row in client.get("/api/auth/principals")}
        # An id the listing lacks is named as typed: the read of its end answers the 404.
        confirm_account_end(
            client, [user], name=display_names.get(user, user), owned=owned, owned_option="--owned", yes=yes
        )
        data = client.delete(f"/api/auth/principals/{seg(user)}", json=compact({"owned": owned}) or None)
    emit_result(ctx_obj, data)
