"""The server package's contribution to the ``tai`` command.

:func:`register` is the ``tai.commands`` entry point. It receives the compiled
root click group and mounts every command the server adds beyond the remote
client: the local Typer commands (``db``, ``doctor``, ``catalog``, ``openapi``),
the runtime launchers (``serve``, ``backend``, ``metrics``), the offline
validators (``config lint``, ``manifest validate``), ``plugins rebuild`` and ``doors export``
attached onto the client's own ``config``/``manifest``/``plugins``/``doors`` groups. A missing
attach target is a wiring error and raises loudly. It also registers the host-side handlers of
``tai setup --recover`` and ``tai plugins uninstall --offline``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

import click
import typer
from typer.main import get_command

from tai42_skeleton.cli import backend, mcp_app, metrics, offline
from tai42_skeleton.cli.native import (
    catalog,
    db,
    doctor,
    doors,
    openapi,
    plugins_rebuild,
    plugins_uninstall,
    setup_recover,
)


def _attach_leaf(root: click.Group, parent_name: str, fn: Callable[..., None], name: str) -> None:
    """Compile the command ``fn`` and add it as ``name`` under the client's ``parent_name`` group.

    An attached command emits human diagnostics and an exit code only — no JSON output — so no ``--json``
    flag is injected. The parent group is created by the client; if it is absent the wiring is broken, so raise.
    """
    parent = root.commands.get(parent_name)
    if parent is None or getattr(parent, "commands", None) is None:
        raise RuntimeError(f"cannot attach '{name}': the '{parent_name}' command group is not mounted")
    holder = typer.Typer(add_completion=False)
    holder.command(name)(fn)
    compiled = get_command(holder)
    # A single-command Typer app compiles to that command directly; a multi-command
    # one to a group. Either way extract the one leaf.
    raw_leaf = compiled.commands[name] if isinstance(compiled, click.Group) else compiled
    leaf = cast(click.Command, raw_leaf)
    leaf.name = name
    cast(click.Group, parent).add_command(leaf, name)


def register(group: click.Group) -> None:
    """Mount the server's local and runtime commands onto the ``tai`` root group."""
    from tai42_cli.app import inject_json_flag, mount_launcher
    from tai42_cli.commands.plugins import register_offline_uninstall
    from tai42_cli.commands.setup import register_recovery

    # ``tai setup --recover`` and ``tai plugins uninstall --offline`` are host-side actions:
    # the cli's command holds the flag and its user-facing shaping, and the server package
    # fills the handler that runs on the deployment.
    register_recovery(setup_recover.recover)
    register_offline_uninstall(plugins_uninstall.uninstall)

    # Local Typer commands: compile them together, give every leaf the trailing
    # ``--json`` form, then move each onto the root group.
    local_app = typer.Typer()
    local_app.add_typer(db.app, name="db")
    local_app.command(name="doctor")(doctor.doctor)
    local_app.command(name="catalog")(catalog.catalog)
    local_app.command(name="openapi")(openapi.openapi)
    compiled = cast(click.Group, get_command(local_app))
    inject_json_flag(compiled)
    for name, command in compiled.commands.items():
        group.add_command(command, name)

    # Runtime launchers — raw click commands, no JSON output of their own.
    mount_launcher(group, mcp_app.cli, "serve")
    mount_launcher(group, backend.main, "backend")
    mount_launcher(group, metrics.main, "metrics")

    # Offline validators and the plugins rebuild attach onto the client's own remote groups.
    _attach_leaf(group, "config", offline.config_lint, "lint")
    _attach_leaf(group, "manifest", offline.manifest_validate, "validate")
    _attach_leaf(group, "plugins", plugins_rebuild.rebuild, "rebuild")
    _attach_leaf(group, "doors", doors.export, "export")
