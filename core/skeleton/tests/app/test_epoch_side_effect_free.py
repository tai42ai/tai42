"""The side-effect-free-build proof: a FAILED epoch build leaves ZERO global mutation.

A profile-apply reload whose build fails must discard the half-built epoch with the
live epoch untouched. These drive ``reload_config`` (which collapses onto
``build_and_swap_epoch``) through the reload gate exactly as production does, and pin
the specific globals the side-effect-free sweep protects:

* the four generation registries (connector, identity, accounts, operation) are
  BIT-IDENTICAL to their pre-build committed contents — a staged build's registrations
  never reach the committed maps the request path reads;
* the process spine fields ``_manifest`` / ``_failed_mcps`` / ``_mcp_bound_tools`` are
  the same live-epoch objects, unchanged;
* the storage provider and the resource manager over it are the live generation's own;
* the old serving surface keeps answering, and the env is restored exactly.

The failing build uses a broken scalar-slot plugin, so the abort fires deep in the REAL
rebuild after ``start()`` has already staged the fresh generation's registries — the
exact window the staged-commit primitive protects.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
from typing import Any

import pytest
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app.epoch import current_epoch
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.manifest import Manifest

from .._fakes.app_storage import install_app_storage
from ._asgi_dispatch import asgi_get
from ._stored_config import stub_stored_config

_HEADLINE_ROUTER = "tests.app._fixtures.headline_router"
_HEADLINE_PATH = "/api/headline-probe"


pytestmark = pytest.mark.usefixtures("process_env_restored", "route_registry_restored")


def _committed_registry_snapshots() -> dict[str, dict]:
    """A deep-enough snapshot of the four generation registries' COMMITTED contents."""
    from tai42_kit.access_control import registry as identity_registry
    from tai42_kit.accounts import registry as accounts_registry

    from tai42_skeleton.connectors.providers import registry as connector_registry
    from tai42_skeleton.operations.registry import operation_registry

    return {
        "connector": dict(connector_registry._GENERATION.committed()),
        "identity": dict(identity_registry._PROVIDERS._generation.committed()),
        "accounts": dict(accounts_registry.iter_accounts_provider_factories()),
        "operation": {metadata.name: metadata for metadata in operation_registry.all()},
    }


def test_failed_build_leaves_the_four_registries_bit_identical(monkeypatch):
    """The connector/identity/accounts/operation registries the request path reads are
    UNCHANGED after a failed build — the staged generation's registrations never touched
    the committed maps."""
    good = {"default_routers": "none", "routers_modules": [_HEADLINE_ROUTER]}
    broken = {"default_routers": "none", "storage_module": "totally_bogus_pkg_xyz"}
    reload_env = {"ACCESS_CONTROL_ENABLE": "false"}

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({"default_routers": "none"})):
            stub_stored_config(monkeypatch, manifest=good, env=reload_env)
            await reload_gate.run(app.admin.reload_config, reimports=True)

            live = current_epoch()
            live_core = live.core
            before = _committed_registry_snapshots()
            manifest_before = app._manifest
            failed_before = dict(app._failed_mcps)
            bound_before = {t: set(v) for t, v in app._mcp_bound_tools.items()}

            stub_stored_config(
                monkeypatch, manifest=broken, env={"ACCESS_CONTROL_ENABLE": "false", "TAI_EPOCH_NEW": "x"}
            )
            with pytest.raises(Exception, match="totally_bogus_pkg_xyz"):
                await reload_gate.run(app.admin.reload_config, reimports=True)

            # The four committed registries are bit-identical to their pre-build contents.
            assert _committed_registry_snapshots() == before

            # The live epoch, its core, and the spine fields are the SAME, unchanged.
            assert current_epoch() is live
            assert current_epoch().core is live_core
            assert app._manifest is manifest_before
            assert dict(app._failed_mcps) == failed_before
            assert {t: set(v) for t, v in app._mcp_bound_tools.items()} == bound_before

            # The old surface keeps serving, and the proposed env never lingered.
            status, body = await asgi_get(current_epoch().serving_app, _HEADLINE_PATH)
            assert status == 200, (status, body)
            assert json.loads(body) == {"served": True}
            assert "TAI_EPOCH_NEW" not in os.environ

    try:
        asyncio.run(run())
    finally:
        os.environ.pop("TAI_EPOCH_NEW", None)
        reset_all_settings()


def test_the_storage_is_the_one_the_serving_generation_registered(monkeypatch):
    """Requests read the live generation's storage while another is built, after a refused change too, and
    an accepted change of storage, to another or to none, serves from its swap on."""
    install_app_storage(monkeypatch, None)
    env = {"ACCESS_CONTROL_ENABLE": "false"}
    first = {"default_routers": "none", "storage_module": "tests.app._fixtures.storage_first"}
    second = {"default_routers": "none", "storage_module": "tests.app._fixtures.storage_second"}
    refused = {**second, "tools": [{"title": "gone", "module": "totally_bogus_pkg_xyz"}]}

    async def reload_to(manifest: dict[str, Any]) -> None:
        stub_stored_config(monkeypatch, manifest=manifest, env=env)
        await reload_gate.run(app.admin.reload_config, reimports=True)

    def serving_storage() -> str:
        return type(app.storage.provider).__name__

    # Per build, once its storage module is imported: what a request reads, and what the build reads.
    during_builds: list[tuple[str, str]] = []
    import_core_slots = app._import_core_slots

    def import_core_slots_then_read(roles: Any) -> None:
        import_core_slots(roles)
        # A request's work carries no build mark, as a fresh context carries none.
        during_builds.append((contextvars.Context().run(serving_storage), serving_storage()))

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({"default_routers": "none"})):
            monkeypatch.setattr(app, "_import_core_slots", import_core_slots_then_read)
            await reload_to(first)
            provider, manager = app.storage.provider, app.storage.resource_manager
            assert serving_storage() == "FirstStorage"

            with pytest.raises(Exception, match="totally_bogus_pkg_xyz"):
                await reload_to(refused)
            assert app.storage.provider is provider
            assert app.storage.resource_manager is manager

            await reload_to(second)
            assert serving_storage() == "SecondStorage"
            assert app.storage.resource_manager is not manager

            await reload_to({"default_routers": "none"})
            assert app.storage.provider is None

            assert during_builds == [
                ("NoneType", "FirstStorage"),
                ("FirstStorage", "SecondStorage"),
                ("FirstStorage", "SecondStorage"),
                ("SecondStorage", "NoneType"),
            ]

    try:
        asyncio.run(run())
    finally:
        reset_all_settings()


def test_reload_with_open_loop_bound_checkpoint_does_not_raise(monkeypatch):
    """A reload with a live loop-bound checkpoint resource open succeeds, and the swap moves
    the loop onto a fresh registry: the registries are kept per client epoch, the swap advances
    the epoch, so the next use on the serving loop builds a new registry for the new epoch."""
    from tai42_kit.llm.checkpoint import checkpoint_registry as reg_mod

    async def _fake_create(provider, conn_string):
        async def _closer() -> None:
            pass

        return (object(), _closer)

    monkeypatch.setattr(reg_mod, "create_checkpoint_resource", _fake_create)
    monkeypatch.setattr(reg_mod, "get_saver_from_resource", lambda provider, resource: resource)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({"default_routers": "none"})):
            # Open a live loop-bound checkpoint resource on the serving loop the reload's
            # build and swap run on.
            reg = reg_mod.checkpoint_registry()
            await reg.get_checkpointer("memory", "c1")
            assert reg.has_live_resources is True

            stub_stored_config(
                monkeypatch, manifest={"default_routers": "none"}, env={"ACCESS_CONTROL_ENABLE": "false"}
            )
            # The reload MUST NOT raise with a live resource open on the current epoch's
            # registry.
            await reload_gate.run(app.admin.reload_config, reimports=True)

            # The swap advanced the client epoch, so the loop's current registry is a new one.
            assert reg_mod.checkpoint_registry() is not reg

    try:
        asyncio.run(run())
    finally:
        reset_all_settings()
