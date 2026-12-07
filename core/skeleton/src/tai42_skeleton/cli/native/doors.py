"""``tai doors export``: the door registry as the core and every installed plugin declare it, with no server.

The command runs the build's declaring pass on the process app, constructed and bound for the
command and never started: the core's declaring step, every module of ``tai42_skeleton.routers``,
and, of every installed plugin, the modules of its route-carrying items, each imported under the
mount binding its spec gives. It reads no boot manifest, no store and no database, starts no bus,
loads no MCP and runs no handler.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import click
import typer

if TYPE_CHECKING:
    from tai42_skeleton.marketplace.installed_specs import LocatedSpec, UnlocatablePackages


def _installed_specs() -> tuple[list[LocatedSpec], list[UnlocatablePackages]]:
    """Every installed plugin's spec, from the distributions of the process's search path, plugin layer included."""
    from tai42_skeleton.marketplace.environments.activate import activate_plugins_dir
    from tai42_skeleton.marketplace.environments.current_builds import process_search_path
    from tai42_skeleton.marketplace.installed_packages import installed_packages
    from tai42_skeleton.marketplace.installed_specs import installed_plugin_specs

    activate_plugins_dir()
    return installed_plugin_specs(installed_packages(process_search_path()).distributions.values())


def _unlocatable_refusal(items: list[UnlocatablePackages]) -> str:
    from tai42_skeleton.marketplace.installed_specs import unlocatable_fact

    return "\n".join(
        f"{unlocatable_fact(item)}, so the doors it declares cannot be read without importing it; "
        "install it with a path-based editable mode."
        for item in items
    )


def _route_carrying_modules(specs: list[LocatedSpec]) -> list[str]:
    from tai42_skeleton.app.mount_map import ROUTE_CARRYING_KINDS

    # A route-carrying kind is a module-payload kind, which the item model requires a module of.
    return [
        item.module
        for spec, _root in specs
        for item in spec.provides
        if item.kind in ROUTE_CARRYING_KINDS and item.module is not None
    ]


async def _declare_every_door(modules: list[str]) -> None:
    """Run the build's declaring pass: the core step, every core router, each plugin route module under its binding."""
    from tai42_skeleton.access_control.settings import access_control_settings
    from tai42_skeleton.app.core_doors import declare_core_doors
    from tai42_skeleton.app.importer import import_or_reload_package
    from tai42_skeleton.app.mount_map import build_mount_map
    from tai42_skeleton.app.route_registry import _import_all_router_modules

    async def _no_overrides() -> dict[str, dict[str, str]]:
        return {}

    declare_core_doors()
    _import_all_router_modules()
    mount_map = await build_mount_map(modules, access_control_settings().reserved_public_pin_prefixes, _no_overrides)
    for module in modules:
        import_or_reload_package(module, mount_map=mount_map)


async def _export() -> str:
    from tai42_contract.app import tai42_app
    from tai42_kit.doors import declared_doors

    from tai42_skeleton.app import instance
    from tai42_skeleton.operations.response_models.doors import DoorListing

    specs, unlocatable = _installed_specs()
    if unlocatable:
        raise click.ClickException(_unlocatable_refusal(unlocatable))
    with tai42_app.bound(instance.app):
        await _declare_every_door(_route_carrying_modules(specs))
    return DoorListing(doors=declared_doors()).model_dump_json(indent=2)


def export(
    out: Annotated[
        Path | None, typer.Option("--out", help="Write the registry to this file instead of stdout.")
    ] = None,
) -> None:
    """Print the door registry as the core and every installed plugin declare it, without a server.

    Example: ``tai doors export --out doors.json``
    """
    from tai42_skeleton.cli.native.host_boot import run_host_command

    document = run_host_command(_export())
    if out is None:
        typer.echo(document)
        return
    out.write_text(document + "\n")
