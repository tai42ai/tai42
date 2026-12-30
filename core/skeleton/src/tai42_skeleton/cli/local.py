"""The server package's contribution to the ``tai`` command.

:func:`register` is the ``tai.commands`` entry point. It receives the compiled
root click group and mounts every command the server adds beyond the remote
client: the local Typer commands (``db``, ``doctor``, ``catalog``, ``openapi``),
the runtime launchers (``serve``, ``backend``, ``metrics``), the offline
validators (``config lint``, ``manifest validate``), ``marketplace rebuild`` and ``doors export``
attached onto the client's own ``config``/``manifest``/``marketplace``/``doors`` groups. A missing
attach target is a wiring error and raises loudly. It also registers the host-side handlers of
``tai setup --recover`` and ``tai marketplace uninstall --offline``.

This runs every time the ``tai`` CLI is built, for every command, so it loads only the
command definitions: each command and handler imports the server code it runs when it runs.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast

import click
import typer
from typer.main import get_command

from tai42_skeleton.cli import backend, metrics, offline, serve
from tai42_skeleton.cli.native import catalog, db, doctor, doors, marketplace_rebuild, openapi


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


def _recover_on_host(
    setup_token: str, *, key_user: str | None, key_description: str, manifest_path: str | None
) -> dict[str, Any]:
    """The ``tai setup --recover`` handler: run the host-side owner-key recovery."""
    from tai42_skeleton.cli.native.setup_recover import recover

    return recover(setup_token, key_user=key_user, key_description=key_description, manifest_path=manifest_path)


def _uninstall_on_host(ref: str, *, confirm: Callable[[Sequence[Mapping[str, Any]]], None]) -> dict[str, Any]:
    """The ``tai marketplace uninstall --offline`` handler: run the host-side uninstall of ``ref``."""
    from tai42_skeleton.cli.native.marketplace_uninstall import uninstall

    return uninstall(ref, confirm=confirm)


def register(group: click.Group) -> None:
    """Mount the server's local and runtime commands onto the ``tai`` root group."""
    from tai42_cli.app import inject_json_flag, mount_launcher
    from tai42_cli.commands.marketplace import register_offline_uninstall
    from tai42_cli.commands.setup import register_recovery

    # ``tai setup --recover`` and ``tai marketplace uninstall --offline`` are host-side actions:
    # the cli's command holds the flag and its user-facing shaping, and the server package
    # fills the handler that runs on the deployment.
    register_recovery(_recover_on_host)
    register_offline_uninstall(_uninstall_on_host)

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
    mount_launcher(group, serve.cli, "serve")
    mount_launcher(group, backend.main, "backend")
    mount_launcher(group, metrics.main, "metrics")

    # Offline validators and the marketplace rebuild attach onto the client's own remote groups.
    _attach_leaf(group, "config", offline.config_lint, "lint")
    _attach_leaf(group, "manifest", offline.manifest_validate, "validate")
    _attach_leaf(group, "marketplace", marketplace_rebuild.rebuild, "rebuild")
    _attach_leaf(group, "doors", doors.export, "export")
