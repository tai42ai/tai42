"""The undo of a landed update, over the running app's own epoch builds and a real plugin layer.

The install row, the registry and pip are stand-ins; the layer builds, the config write, its build
and the undo's build are the real ones, so what the server then answers is what the undo's build read.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from typing import Any, cast

import pytest
import yaml
from tai42_kit.settings.testing import registrations_kept
from tai42_kit.transport import stdio_launch as stdio_launch_module

from tai42_skeleton.app.instance import app
from tai42_skeleton.app.lifecycle.router_modules import RouterModulesMixin
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.config.service.results import ApplyResult
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.environments import activate as activate_module
from tai42_skeleton.operations._broadcast import FleetBroadcastError

from .._worker_bus import disable_bus
from ..config.fake_pipeline import FakeConfigStore
from ._installer_fakes import Harness, layer_inputs
from ._specs import make_resolved, make_spec, router_item

pytestmark = pytest.mark.usefixtures("process_env_restored")

_PACKAGE = "zzrouteplug"
_REF = "tai42/zzroute"
_ROUTES = """from tai42_contract.app import tai42_app
from tai42_kit.doors import register_door
from starlette.responses import JSONResponse
from tests._route_door import TEST_ROUTES_DOOR

register_door(TEST_ROUTES_DOOR)


@tai42_app.http.custom_route(
    "/ping", ["GET"], summary="p", tags=["x"], response_model=None, no_body_reason="probe", door=TEST_ROUTES_DOOR.name
)
async def ping(request):
    "ping"
    return JSONResponse({"data": {}})
"""


def _version(version: str) -> tuple[dict[str, Any], dict[str, str]]:
    """The registry's answer for ``version`` of the router plugin, and the files pip lays for it."""
    item = router_item(
        name="web",
        module=f"{_PACKAGE}.routes",
        base="declared",
        paths=[{"path": "/ping", "methods": ["GET"], "public": True}],
    )
    spec = make_spec(name="zzroute", package=_PACKAGE, version=version, provides=[item])
    files = {
        f"{_PACKAGE}/__init__.py": "",
        f"{_PACKAGE}/routes.py": _ROUTES,
        f"{_PACKAGE}/tai-plugin.yml": yaml.safe_dump(spec.model_dump(mode="json", exclude_none=True)),
    }
    return make_resolved(spec), files


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    """The installer's stand-ins over the running app's config pipeline and this process's plugin layer."""
    h = Harness()
    h.svc = cast("Any", None)
    monkeypatch.setattr(activate_module, "configured_plugins_dir", lambda: h.plugins_dir)
    monkeypatch.setattr(activate_module._ACTIVE, "target", None)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(stdio_launch_module, "_LAUNCH", stdio_launch_module._no_exposed_commands)

    async def _mounts(_self: object) -> dict[str, dict[str, str]]:
        return {ref: dict(row.route_mounts) for ref, row in h.store.rows.items()}

    monkeypatch.setattr(RouterModulesMixin, "_installed_route_mounts", _mounts)
    with registrations_kept():
        yield h
    for name in [name for name in sys.modules if name.partition(".")[0] == _PACKAGE]:
        del sys.modules[name]


def _served() -> list[str]:
    return [route.path for route in route_registry.live_routes() if route.path.endswith("/ping")]


def _the_next_change_lands_and_does_not_propagate(monkeypatch: pytest.MonkeyPatch) -> None:
    converge = ConfigService.converge

    async def _once(self: ConfigService, persisted: Any) -> ApplyResult:
        monkeypatch.setattr(ConfigService, "converge", converge)
        landed = await converge(self, persisted)
        raise FleetBroadcastError("reload_config", landed.fleet, RuntimeError("the propagation failed"))

    monkeypatch.setattr(ConfigService, "converge", _once)


async def test_an_undone_update_serves_the_plugin_at_the_address_its_row_says(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    disable_bus(monkeypatch)
    first, files = _version("1.0.0")
    second, newer_files = _version("2.0.0")
    harness.pip.layer_files = {_PACKAGE: {"1.0.0": files, "2.0.0": newer_files}}
    base: dict[str, Any] = {"default_routers": "none"}
    harness.cm = cast("Any", FakeConfigStore(manifest=dict(base), env={}))
    async with app.app_context(Manifest.model_validate(base)):
        monkeypatch.setattr(app, "_config_manager", harness.cm)
        harness.registry.resolved = first
        await harness.installer().install(_REF, route_mounts={"web": "old-mount"}, accept_public_routes=True)
        assert _served() == ["/api/old-mount/ping"]

        harness.registry.resolved = second
        _the_next_change_lands_and_does_not_propagate(monkeypatch)
        with pytest.raises(FleetBroadcastError, match="the propagation failed"):
            await harness.installer().update(_REF, route_mounts={"web": "new-mount"}, accept_public_routes=True)

        assert harness.store.rows[_REF].route_mounts == {"web": "old-mount"}
        assert layer_inputs(harness) == [f"{_REF} 1.0.0"]
        assert _served() == ["/api/old-mount/ping"]
