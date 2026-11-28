"""The door registry across a build and a rebuild, filled by the real declarers.

A boot fills the committed generation from the core's declaring step, the router modules the
manifest mounts and every plugin route module it imports; a reload (the epoch build and swap)
declares every door again into a fresh generation, so a plugin the reload's manifest no longer
mounts leaves with its door. The fixture plugins register their one door from each route module
under their packaged mount bindings, as a plugin does.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from tai42_kit.doors import declared_doors
from tai42_kit.doors import registry as door_registry
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app.instance import app
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.app.route_registry import RouteDoorError, route_registry
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.compat import CorePluginBootError

_DIST_ROOT = Path(__file__).parent / "_fixtures" / "_door_plugin_dist"
_PACKAGES = ("door_multi_router_plugin", "door_route_sibling_plugin", "door_public_flip_plugin")

_MULTI_DOOR = "plugin:acme/door-multi-router"
_MULTI_USERS = "door_multi_router_plugin.routes_users"
_MULTI_LOGIN = "door_multi_router_plugin.routes_login"
_USERS_PATH = "/api/door-multi/users/me"
_LOGIN_PATH = "/api/door-multi/login/session"

_SIBLING_DOOR = "plugin:acme/door-route-sibling"
_SIBLING_LEAF = "door_route_sibling_plugin.register"
_SIBLING_PATH = "/api/door-sibling/inbound"

_FLIP_LEAF = "door_public_flip_plugin.routes"

_CORE_BUILD_CACHED = {"system", "schedule", "continuation", "hook", "mcp", "sub-mcp", "api:storage", "api:tools"}


def _forget_fixture_packages() -> None:
    for name in [name for name in sys.modules if name.partition(".")[0] in _PACKAGES]:
        del sys.modules[name]
    importlib.invalidate_caches()


@pytest.fixture(autouse=True)
def _fixture_plugins_on_path(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Put the fixture plugins on ``sys.path``; restore the env, the route table and the doors after."""
    monkeypatch.syspath_prepend(str(_DIST_ROOT))
    _forget_fixture_packages()
    env = dict(os.environ)
    routes = dict(route_registry._routes)  # pyright: ignore[reportPrivateUsage]
    committed_doors = dict(door_registry._DOORS.committed())  # pyright: ignore[reportPrivateUsage]
    yield
    restored = door_registry._DOORS.committed()  # pyright: ignore[reportPrivateUsage]
    restored.clear()
    restored.update(committed_doors)
    _forget_fixture_packages()
    os.environ.clear()
    os.environ.update(env)
    reset_all_settings()
    for key in [key for key in route_registry._routes if key not in routes]:  # pyright: ignore[reportPrivateUsage]
        del route_registry._routes[key]  # pyright: ignore[reportPrivateUsage]


def _manifest(*router_modules: str, default_routers: str = "none") -> dict[str, Any]:
    return {"default_routers": default_routers, "routers_modules": list(router_modules)}


def _door_names() -> set[str]:
    return {declaration.name for declaration in declared_doors()}


def _served(path: str, method: str) -> str | None:
    meta = route_registry.match(path, method)
    return None if meta is None else meta.door


async def _reload(monkeypatch: pytest.MonkeyPatch, manifest: dict[str, Any]) -> None:
    monkeypatch.setattr(app.config.config_manager, "read_manifest", lambda: manifest)
    monkeypatch.setattr(app.config.config_manager, "read_env", dict)
    await reload_gate.run(app.admin.reload_config, reimports=True)


def test_a_reload_holds_every_door_the_boot_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest(default_routers="all")

    async def run() -> None:
        async with app.app_context(Manifest.model_validate(manifest)):
            booted = _door_names()
            assert booted >= _CORE_BUILD_CACHED
            await _reload(monkeypatch, manifest)
            assert _door_names() == booted

    asyncio.run(run())


def test_a_plugin_the_reload_drops_has_its_door_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    with_plugin = _manifest(_MULTI_USERS, _MULTI_LOGIN)
    without = _manifest()

    async def run() -> None:
        async with app.app_context(Manifest.model_validate(with_plugin)):
            assert _MULTI_DOOR in _door_names()
            await _reload(monkeypatch, without)
            names = _door_names()
            assert _MULTI_DOOR not in names
            assert names >= _CORE_BUILD_CACHED

    asyncio.run(run())


@pytest.mark.parametrize(
    ("modules", "paths"),
    [
        ((_MULTI_USERS,), ((_USERS_PATH, "GET"),)),
        ((_MULTI_USERS, _MULTI_LOGIN), ((_USERS_PATH, "GET"), (_LOGIN_PATH, "POST"))),
    ],
    ids=["one-module", "both-modules"],
)
def test_a_multi_router_plugin_holds_its_door_over_every_mounted_route(
    monkeypatch: pytest.MonkeyPatch, modules: tuple[str, ...], paths: tuple[tuple[str, str], ...]
) -> None:
    manifest = _manifest(*modules)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate(manifest)):
            for _ in range(2):
                assert _MULTI_DOOR in _door_names()
                for path, method in paths:
                    assert _served(path, method) == _MULTI_DOOR
                await _reload(monkeypatch, manifest)

    asyncio.run(run())


def test_a_route_sibling_plugin_holds_its_door_across_a_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest(_SIBLING_LEAF)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate(manifest)):
            for _ in range(2):
                assert _SIBLING_DOOR in _door_names()
                assert _served(_SIBLING_PATH, "POST") == _SIBLING_DOOR
                await _reload(monkeypatch, manifest)

    asyncio.run(run())


def test_a_public_spec_row_under_a_caller_plugin_door_is_refused_at_registration() -> None:
    manifest = Manifest.model_validate(_manifest(_FLIP_LEAF))

    async def run() -> None:
        async with app.app_context(manifest):
            pass

    with pytest.raises(CorePluginBootError) as refused:
        asyncio.run(run())
    assert isinstance(refused.value.__cause__, RouteDoorError)
    message = str(refused.value.__cause__)
    assert "/api/door-flip/open" in message
    assert "'plugin:acme/door-public-flip'" in message
