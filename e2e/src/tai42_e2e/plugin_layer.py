"""Forge a stack's plugin install by hand, as a marketplace install leaves it.

A spec uses this where the stack must start from a layer a marketplace install could
not build itself: a plugin whose range or dependencies no index serves, or a plugin
that must be importable before the stack ever boots. A stack with the default database
also gets the install-store row the install had written, since a starting server
verifies its plugins directory against those rows.
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml
from psycopg.types.json import Json
from tai42_skeleton.marketplace.environments.layout import BuildInput, layer_dir, new_build_id, write_build_record
from tai42_skeleton.marketplace.environments.swap import point_current

from tai42_e2e.fixture_catalog import workspace_contract_range
from tai42_e2e.pkgsource import build_fixture_wheel
from tai42_e2e.stack_postgres import connect_stack_postgres
from tai42_e2e.topology import StackResources


@dataclass(frozen=True)
class LaidPlugin:
    """A plugins directory whose current layer build holds one fixture plugin, and what its install recorded."""

    directory: Path
    built_from: BuildInput
    plugin_yml: str


def _spec_ref(plugin_yml: str) -> str:
    spec = yaml.safe_load(plugin_yml)
    return f"{spec['namespace']}/{spec['name']}"


def lay_fixture_plugin(source: Path, version: str, work_dir: Path) -> LaidPlugin:
    """Forge the fixture plugin at ``source`` into a wheel at ``version``, its contract range the workspace's,
    and lay it as the current layer build of a plugins directory under ``work_dir``, as a pypi install of it
    leaves the layer.

    The spec is read for its ``namespace/name`` alone, so a plugin whose items the server refuses is laid too."""
    wheel_dir = work_dir / "wheel"
    wheel_dir.mkdir()
    wheel = build_fixture_wheel(source, version, wheel_dir, contract_range=workspace_contract_range())
    built_from = BuildInput(
        ref=_spec_ref(wheel.plugin_yml), package=wheel.project, version=version, source="pypi", sha256=None
    )
    directory = work_dir / "plugins"
    directory.mkdir()
    lay_wheel_as_current_layer(directory, wheel.path, built_from)
    return LaidPlugin(directory=directory, built_from=built_from, plugin_yml=wheel.plugin_yml)


def lay_wheel_as_current_layer(plugins_dir: Path, wheel: Path, built_from: BuildInput) -> None:
    """Install ``wheel``'s own distribution into a new layer build under ``plugins_dir``,
    record it as built from ``built_from`` and make it the layer's current build.

    ``--no-deps`` because only the plugin's own distribution lands in the layer: its
    dependencies are the image's own, or a range no index serves.
    """
    environment = layer_dir(plugins_dir)
    build_id = new_build_id()
    build = environment.build(build_id)
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--no-deps", "--prefix", str(build), str(wheel)],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"pip install --prefix failed for {wheel.name} (exit {proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
        )
    write_build_record(build, [built_from], [])
    point_current(environment, build_id)


def record_install_row(resources: StackResources, built_from: BuildInput, plugin_yml: str) -> None:
    """Insert the install-store row a pypi install of ``built_from`` had written, with
    ``plugin_yml`` as its spec, into the stack's own database (the per-stack Postgres clone
    the marketplace store binds to through the ``default`` database)."""
    with (
        connect_stack_postgres(resources) as conn,
        conn.cursor() as cur,
    ):
        cur.execute(
            "INSERT INTO marketplace_installs (ref, version, source, spec) VALUES (%s, %s, %s, %s)",
            (built_from.ref, built_from.version, built_from.source, Json(yaml.safe_load(plugin_yml))),
        )
        conn.commit()


def move_install_row_version(resources: StackResources, ref: str, version: str) -> None:
    """Move the install-store row of ``ref`` to ``version`` in the stack's own database, as
    the store reads once that version is the one installed. Raises when no row names ``ref``."""
    with (
        connect_stack_postgres(resources) as conn,
        conn.cursor() as cur,
    ):
        cur.execute("UPDATE marketplace_installs SET version = %s WHERE ref = %s", (version, ref))
        if cur.rowcount != 1:
            raise RuntimeError(f"the install store holds no row for {ref}; nothing moved to {version}")
        conn.commit()
