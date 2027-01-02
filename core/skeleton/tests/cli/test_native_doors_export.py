"""``tai doors export``: the door registry as the core and every installed plugin declare it, with no server.

Each case runs the command in its own process with no server, store, database or manifest
configured, over an environment the test lays out the way pip leaves one: the core's doors and the
doors of every installed plugin's route-carrying items, and nothing a plugin's other items or a
server package's own environment would declare.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from tests._fakes.plugin_environment_dists import current_layer_build, install_fake_server_dist
from tests.db._hook_editable import DIST as HOOK_DIST
from tests.db._hook_editable import lay_out as lay_out_hook_editable
from tests.db._hook_editable import spec_yaml as hook_editable_spec

from tai42_skeleton.marketplace.environments.layout import layer_site_dirs, server_dir
from tai42_skeleton.marketplace.environments.swap import point_current

_TAI_PROCESS = Path(__file__).parent / "_tai_process.py"

_CORE_DOORS = {
    "api:agents",
    "api:auth",
    "api:backend",
    "api:backup",
    "api:channels",
    "api:checkpoints",
    "api:config",
    "api:connections",
    "api:connectors",
    "api:conversations",
    "api:conversations-messages",
    "api:doors",
    "api:extensions",
    "api:hooks",
    "api:interactions",
    "api:jq-library",
    "api:keys",
    "api:login",
    "api:manifest",
    "api:marketplace",
    "api:media-formats",
    "api:member-actions",
    "api:members",
    "api:notifications",
    "api:observability",
    "api:plugins",
    "api:presets",
    "api:principals",
    "api:publications",
    "api:publishing",
    "api:resources",
    "api:runs",
    "api:sandbox",
    "api:schedules",
    "api:setup",
    "api:states",
    "api:storage",
    "api:sub-mcp",
    "api:system-kinds",
    "api:templates",
    "api:tool-extensions",
    "api:tool-meta",
    "api:tools",
    "api:trigger-links",
    "api:variables",
    "client-identity",
    "code",
    "continuation",
    "health",
    "hook",
    "mcp",
    "media-conversion",
    "metrics",
    "published",
    "published-tools",
    "schedule",
    "studio",
    "sub-mcp",
    "system",
    "tls-ask",
    "trigger-link",
    "well-known",
}

_ROUTES_MODULE = """\
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

DOOR = DoorDeclaration(name={door!r}, identity="caller", thread="none", owner={ref!r})
register_door(DOOR)


@tai42_app.http.custom_route(
    "/ping",
    methods=["GET"],
    door=DOOR.name,
    action="read",
    summary="Probe route",
    tags=["probe"],
    response_model=None,
    no_body_reason="test fixture: response body not under test",
)
async def ping(_request: Request) -> Response:
    return JSONResponse({{"data": {{}}}})
"""

# An item module whose import raises: ``export`` never imports it.
_TOOLS_MODULE = "raise RuntimeError('the doors export imported a module of an item that carries no routes')\n"


def _spec(name: str, package: str) -> str:
    """The packaged spec of plugin ``acme/<name>``, distribution ``<name>``, top-level package ``package``."""
    return (
        "spec_version: 1\n"
        "namespace: acme\n"
        f"name: {name}\n"
        f"package: {name}\n"
        "version: 1.0.0\n"
        "description: A neutral door-declaring plugin\n"
        "license: Apache-2.0\n"
        "contract: '>=0.1,<1000'\n"
        "categories: [dev]\n"
        "provides:\n"
        "  - kind: router\n"
        "    name: probe\n"
        f"    module: {package}.routes\n"
        "    description: d\n"
        "    routes:\n"
        f"      base: {name}\n"
        "      paths:\n"
        "        - path: /ping\n"
        "          methods: [GET]\n"
        "          public: false\n"
        "  - kind: tool\n"
        "    name: probe_tools\n"
        f"    module: {package}.tools\n"
        "    description: d\n"
    )


def _plugin_files(name: str, package: str) -> dict[str, str]:
    """The site-relative files of plugin ``acme/<name>``, whose top-level package is ``package``."""
    return {
        f"{package}/tai-plugin.yml": _spec(name, package),
        f"{package}/routes.py": _ROUTES_MODULE.format(door=_door(name), ref=f"acme/{name}"),
        f"{package}/tools.py": _TOOLS_MODULE,
    }


def _door(name: str) -> str:
    return f"plugin:acme/{name}"


def _install_plugin(site: Path, name: str) -> None:
    """Lay plugin ``acme/<name>`` into ``site`` as pip leaves one: its package and a ``.dist-info`` recording it."""
    package = name.replace("-", "_")
    files = {f"{package}/__init__.py": "", **_plugin_files(name, package)}
    for relative, body in files.items():
        (site / relative).parent.mkdir(parents=True, exist_ok=True)
        (site / relative).write_text(body, encoding="utf-8")
    info = site / f"{package}-1.0.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0.0\n", encoding="utf-8")
    rows = [*files, f"{info.name}/METADATA", f"{info.name}/RECORD"]
    (info / "RECORD").write_text("".join(f"{row},,\n" for row in rows), encoding="utf-8")


def _export(
    tmp_path: Path, *sites: Path, plugins_dir: Path | None = None, out: Path | None = None
) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    if plugins_dir is not None:
        env["TAI_PLUGINS_DIR"] = str(plugins_dir)
    arguments = ["doors", "export", *(["--out", str(out)] if out is not None else [])]
    return subprocess.run(
        [sys.executable, str(_TAI_PROCESS), *map(str, sites), "--", *arguments],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=180,
        check=False,
    )


def _exported(completed: subprocess.CompletedProcess[str]) -> dict[str, dict[str, Any]]:
    assert completed.returncode == 0, completed.stderr
    return {door["name"]: door for door in json.loads(completed.stdout)["doors"]}


@pytest.fixture
def site(tmp_path: Path) -> Path:
    directory = tmp_path / "site"
    _install_plugin(directory, "door-export-probe")
    return directory


def test_every_core_door_and_the_plugin_route_item_door_are_printed_without_importing_its_other_items(
    tmp_path: Path, site: Path
) -> None:
    doors = _exported(_export(tmp_path, site))
    assert set(doors) >= _CORE_DOORS
    assert doors[_door("door-export-probe")] == {
        "name": _door("door-export-probe"),
        "identity": "caller",
        "thread": "none",
        "may_start": [],
        "studio_page": None,
        "owner": "acme/door-export-probe",
    }


def test_the_engine_and_the_sessions_doors_are_printed_with_the_agents_page(tmp_path: Path, site: Path) -> None:
    doors = _exported(_export(tmp_path, site))
    assert {name: doors[name]["studio_page"] for name in ("engine", "api:sessions")} == {
        "engine": "agents",
        "api:sessions": "agents",
    }


def test_the_export_writes_the_registry_under_out(tmp_path: Path, site: Path) -> None:
    out = tmp_path / "doors.json"
    completed = _export(tmp_path, site, out=out)
    assert completed.returncode == 0, completed.stderr
    assert {door["name"] for door in json.loads(out.read_text())["doors"]} >= _CORE_DOORS


def test_an_unlocatable_distribution_refuses_the_export(tmp_path: Path, site: Path) -> None:
    install = lay_out_hook_editable(tmp_path / "hook", "editables", spec_text=hook_editable_spec())
    out = tmp_path / "doors.json"
    completed = _export(tmp_path, site, install.site, out=out)
    assert completed.returncode != 0
    assert '"doors"' not in completed.stdout
    assert not out.exists()
    assert repr(HOOK_DIST) in completed.stderr
    assert "path-based editable mode" in completed.stderr


def test_a_current_layer_build_plugin_off_the_search_path_is_printed(tmp_path: Path, site: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _install_plugin(layer_site_dirs(current_layer_build(plugins_dir))[0], "door-layer-probe")
    doors = _exported(_export(tmp_path, site, plugins_dir=plugins_dir))
    assert {_door("door-export-probe"), _door("door-layer-probe")} <= set(doors)


def test_with_no_plugins_directory_the_search_path_plugins_alone_are_printed(tmp_path: Path, site: Path) -> None:
    _install_plugin(layer_site_dirs(current_layer_build(tmp_path / "plugins"))[0], "door-layer-probe")
    doors = _exported(_export(tmp_path, site))
    assert _door("door-export-probe") in doors
    assert _door("door-layer-probe") not in doors


def test_a_current_server_build_contributes_no_door(tmp_path: Path, site: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    current_layer_build(plugins_dir)
    environment = server_dir(plugins_dir, "door-server-probe")
    build_id = "20260101T000000Z-000000"
    files = _plugin_files("door-server-probe", "door_server_probe")
    install_fake_server_dist(environment.build(build_id), "door-server-probe", "1.0.0", files=files)
    point_current(environment, build_id)
    doors = _exported(_export(tmp_path, site, plugins_dir=plugins_dir))
    assert _door("door-export-probe") in doors
    assert _door("door-server-probe") not in doors
