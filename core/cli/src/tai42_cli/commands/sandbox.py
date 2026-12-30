"""``tai sandbox`` — inspect the sandbox provider, and manage and share the sandbox profiles.

Thin wrappers over the authed ``/api/sandbox`` routes. ``info`` is read-only: it reports
whether a sandbox provider is installed along with the resolved security-as-config
policy (the empty state still carries the policy, so it reads as identity, not error).
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated

import typer
from tai42_contract.sandbox import SandboxNetwork

from tai42_cli.commands._common import (
    app_context,
    compact,
    covers,
    emit_records,
    emit_result,
    seg,
    unset_options,
)
from tai42_cli.commands._sharing import register_sharing_commands

app = typer.Typer(
    name="sandbox",
    help="Inspect the sandbox provider, and manage and share the sandbox profiles.",
    no_args_is_help=True,
)

profiles_app = typer.Typer(name="profiles", help="Manage and share the sandbox profiles.", no_args_is_help=True)
app.add_typer(profiles_app)

_PROFILE_HELP = "Sandbox profile name."

_Profile = Annotated[str, typer.Argument(help=_PROFILE_HELP)]
_Description = Annotated[str | None, typer.Option("--description", help="One line on what the profile is for.")]
_Network = Annotated[
    SandboxNetwork | None,
    typer.Option(
        "--network",
        help="The network tier; tai sandbox info prints the provider's. Unset, the most the person's reach allows.",
    ),
]
_Cpu = Annotated[
    float | None,
    typer.Option(
        "--cpu", help="CPU cores. Unset, the provider's default. A limit the provider cannot hold is refused."
    ),
]
_MemoryMb = Annotated[
    int | None,
    typer.Option(
        "--memory-mb", help="Memory in MiB. Unset, the provider's default. A limit the provider cannot hold is refused."
    ),
]
_DiskClass = Annotated[
    str | None,
    typer.Option("--disk-class", help="A disk class named on the provider's page. Unset, the provider's default."),
]
_IDLE_HELP = "How long a sandbox may sit idle, in seconds."


class _Unset(StrEnum):
    """The options ``--unset`` undoes."""

    NETWORK = "network"
    CPU = "cpu"
    MEMORY_MB = "memory-mb"
    DISK_CLASS = "disk-class"


#: The ``--unset`` names: the body's key, and what it is sent as.
_UNSET_OPTIONS: dict[str, tuple[str, None]] = {name: (name.replace("-", "_"), None) for name in _Unset}


@app.command("info")
@covers(("GET", "/api/sandbox"))
def sandbox_info(ctx: typer.Context) -> None:
    """Show the registered sandbox provider's identity and resolved policy (or the empty state).

    Example: ``tai sandbox info``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/sandbox")
    emit_result(ctx_obj, data)


@profiles_app.command("list")
@covers(("GET", "/api/sandbox/profiles"))
def list_sandbox_profiles(ctx: typer.Context) -> None:
    """List the sandbox profiles in your reach, each with its limits.

    Example: ``tai sandbox profiles list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/sandbox/profiles")
    emit_records(
        ctx_obj,
        data,
        ["name", "owner", "visibility", "enabled", "network", "cpu", "memory_mb", "disk_class", "idle_seconds"],
        items_key="items",
    )


@profiles_app.command("get")
@covers(("GET", "/api/sandbox/profiles/{name}"))
def get_sandbox_profile(ctx: typer.Context, name: _Profile) -> None:
    """Show a sandbox profile in your reach.

    Example: ``tai sandbox profiles get small``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/sandbox/profiles/{seg(name)}")
    emit_result(ctx_obj, data)


@profiles_app.command("create")
@covers(("POST", "/api/sandbox/profiles"))
def create_sandbox_profile(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Letters, digits, _ and -, at most 64. It never changes.")],
    idle_seconds: Annotated[int, typer.Option("--idle-seconds", help=_IDLE_HELP)],
    description: _Description = None,
    network: _Network = None,
    cpu: _Cpu = None,
    memory_mb: _MemoryMb = None,
    disk_class: _DiskClass = None,
    principals: Annotated[
        list[str] | None, typer.Option("--with", help="A principal to share it with; repeat for more.")
    ] = None,
) -> None:
    r"""Make a sandbox profile (admin only).

    Example: ``tai sandbox profiles create small --cpu 0.5 --memory-mb 512 \
    --idle-seconds 900``
    """
    body = compact(
        {
            "name": name,
            "description": description,
            "network": network,
            "cpu": cpu,
            "memory_mb": memory_mb,
            "disk_class": disk_class,
            "idle_seconds": idle_seconds,
            "with": principals or None,
        }
    )
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post("/api/sandbox/profiles", json=body)
    emit_result(ctx_obj, data)


@profiles_app.command("edit")
@covers(("PUT", "/api/sandbox/profiles/{name}"))
def edit_sandbox_profile(
    ctx: typer.Context,
    name: _Profile,
    description: _Description = None,
    network: _Network = None,
    cpu: _Cpu = None,
    memory_mb: _MemoryMb = None,
    disk_class: _DiskClass = None,
    idle_seconds: Annotated[int | None, typer.Option("--idle-seconds", help=_IDLE_HELP)] = None,
    unset: Annotated[
        list[_Unset] | None, typer.Option("--unset", help="Undo that option's value (repeatable).")
    ] = None,
) -> None:
    """Edit a sandbox profile's values (admin only); a value not named stays as it is.

    Example: ``tai sandbox profiles edit small --memory-mb 1024 --unset cpu``
    """
    body = compact(
        {
            "description": description,
            "network": network,
            "cpu": cpu,
            "memory_mb": memory_mb,
            "disk_class": disk_class,
            "idle_seconds": idle_seconds,
        }
    )
    body |= unset_options(body, unset or [], _UNSET_OPTIONS)
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(f"/api/sandbox/profiles/{seg(name)}", json=body)
    emit_result(ctx_obj, data)


@profiles_app.command("delete")
@covers(("DELETE", "/api/sandbox/profiles/{name}"))
def delete_sandbox_profile(ctx: typer.Context, name: _Profile) -> None:
    """Delete a sandbox profile of yours; an agent or connector naming it fails at its next open or start.

    Example: ``tai sandbox profiles delete small``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/sandbox/profiles/{seg(name)}")
    emit_result(ctx_obj, data)


register_sharing_commands(
    profiles_app,
    group="sandbox profiles",
    noun_with_article="a sandbox profile",
    path="/api/sandbox/profiles/{name}",
    argument_help=_PROFILE_HELP,
)
