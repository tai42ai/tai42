"""The per-epoch serving surface + the build/swap primitive a profile apply calls.

These drive the epoch spine in isolation through its injectable ``rebuild`` /
``build_serving_app`` seams, so the build/swap/discard contract is asserted
without booting a full server. The production defaults wire the same seams to the
running app.
"""

from __future__ import annotations

import asyncio
import contextvars
import gc
import os
import sys
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path
from typing import ClassVar

import pytest
from pydantic_settings import BaseSettings, SettingsConfigDict
from tai42_contract.app import tai42_app
from tai42_kit.clients.base import advance_client_epoch, current_client_epoch
from tai42_kit.fork_gate import fork_gate
from tai42_kit.process_lock import ProcessLock
from tai42_kit.settings import (
    TaiBaseSettings,
    bind_respawn_class_env,
    declare_env_reader,
    env_readers,
    owned_env_prefixes,
    register_settings_again,
    registered_settings,
    reset_all_settings,
)
from tai42_kit.settings import registry as settings_registry
from tai42_kit.settings.cache_registry import (
    _stamp_settings,
    settings_cache,
    sweep_stale_settings,
)
from tai42_kit.time_testing import (
    WAIT_TIMEOUT_S,
    in_virtual_time,
    park_until,
    poll_until,
    poll_until_blocking,
    run_on_virtual_clock,
    wait_reached,
)
from tests._fakes.rebuild import empty_manifest, no_rebuild
from tests._route_door import TEST_ROUTES_DOOR
from tests._staged_generations import stage_in_place_of_the_route_registry

from tai42_skeleton.app import admission as admission_mod
from tai42_skeleton.app import applied_env
from tai42_skeleton.app import epoch as epoch_mod
from tai42_skeleton.app import epoch_retire as epoch_retire_mod
from tai42_skeleton.app import retired_generations as retired_mod
from tai42_skeleton.app.admission import EpochAdmissionApp, mark_current_request_drain_exempt
from tai42_skeleton.app.discarded_build import is_discarded_build_failure
from tai42_skeleton.app.epoch import (
    Epoch,
    build_and_swap_epoch,
    current_epoch,
    current_epoch_or_none,
)
from tai42_skeleton.app.importer import import_or_reload_package
from tai42_skeleton.app.lifecycle import TaiMCPLifecycleMixin
from tai42_skeleton.app.lifecycle.config_reload import awaiting_respawn
from tai42_skeleton.app.reload_gate import hold_recorded, recorded_wait, reload_gate
from tai42_skeleton.config.deployment_env import DeploymentOwnership
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.utils.tasks import cancel_and_wait

from ._admitted_request import served_request
from ._boot_generation import ClosingSupervisor, SentinelServingApp, epoch_state_reset, install_boot, serve_sentinel
from ._deferred_retire_tail import deferred_tails_finished
from ._drain_report import DRAIN_ERROR

pytestmark = pytest.mark.usefixtures(epoch_state_reset.__name__)


def _time_drains(monkeypatch: pytest.MonkeyPatch, epoch: Epoch) -> list[float]:
    """Record how long each in-flight drain of ``epoch`` waits, in seconds.

    The drain is timed apart from the rest of the retire (settings reset, pool drain), whose
    duration depends on the host: a drain that waits on a request runs out its whole budget,
    one that finds the generation idle returns at once.
    """
    durations: list[float] = []
    drain = epoch._drain_in_flight

    async def _timed(deadline: float, **kwargs: bool) -> bool:
        loop = asyncio.get_running_loop()
        start = loop.time()
        try:
            return await drain(deadline, **kwargs)
        finally:
            durations.append(loop.time() - start)

    monkeypatch.setattr(epoch, "_drain_in_flight", _timed)
    return durations


# -- side-effect-free build ---------------------------------------------------


async def test_failed_build_keeps_old_surface_and_restores_env_and_raises_loudly() -> None:
    app_state = install_boot("boot-app")
    boot_epoch = current_epoch()
    os.environ["TAI_EPOCH_TEST_EXISTING"] = "old"
    env_before = dict(os.environ)

    async def _rebuild(_epoch: Epoch, _manifest: Manifest) -> None:
        # By now the primitive has applied the proposed env; the failure must leave
        # zero live-state mutation once it unwinds.
        assert os.environ["TAI_EPOCH_TEST_KEY"] == "proposed"
        raise RuntimeError("deliberate build failure")

    with pytest.raises(RuntimeError, match="deliberate build failure"):
        await build_and_swap_epoch(
            {"TAI_EPOCH_TEST_KEY": "proposed"},
            rebuild=_rebuild,
            build_serving_app=serve_sentinel("should-not-build"),
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
        )

    # Old surface still serving: the slot + the current-epoch pointer are untouched.
    assert app_state["app"].name == "boot-app"
    assert current_epoch() is boot_epoch
    # os.environ restored EXACTLY, including the key the proposed env introduced.
    assert dict(os.environ) == env_before
    assert "TAI_EPOCH_TEST_KEY" not in os.environ

    del os.environ["TAI_EPOCH_TEST_EXISTING"]


async def test_failed_build_does_not_advance_the_live_epoch_pointer() -> None:
    install_boot("boot-app")
    boot_number = current_epoch().number

    with pytest.raises(ValueError, match="boom"):
        await build_and_swap_epoch(
            {"K": "v"},
            rebuild=lambda _epoch, _manifest: (_ for _ in ()).throw(ValueError("boom")),
            build_serving_app=serve_sentinel("x"),
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
        )

    assert current_epoch().number == boot_number


async def test_a_failed_build_raises_a_failure_marked_as_a_discarded_build() -> None:
    install_boot("boot-app")

    with pytest.raises(RuntimeError, match="deliberate build failure") as raised:
        await build_and_swap_epoch(
            {"K": "v"},
            rebuild=lambda _epoch, _manifest: (_ for _ in ()).throw(RuntimeError("deliberate build failure")),
            build_serving_app=serve_sentinel("x"),
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
        )

    assert is_discarded_build_failure(raised.value)


async def test_the_build_reads_its_manifest_under_the_proposed_env_and_rebuilds_from_it() -> None:
    install_boot("boot-app")
    manifest = Manifest.model_validate({})
    read_under: list[str | None] = []
    rebuilt_from: list[Manifest] = []

    def _read_manifest() -> Manifest:
        read_under.append(os.environ.get("TAI_EPOCH_TEST_KEY"))
        return manifest

    async def _rebuild(_epoch: Epoch, handed: Manifest) -> None:
        rebuilt_from.append(handed)

    await epoch_mod.build_and_discard_epoch(
        {"TAI_EPOCH_TEST_KEY": "proposed"},
        rebuild=_rebuild,
        build_serving_app=serve_sentinel("proven"),
        ownership=DeploymentOwnership(),
        read_manifest=_read_manifest,
    )

    assert read_under == ["proposed"]
    assert len(rebuilt_from) == 1
    assert rebuilt_from[0] is manifest


async def test_a_manifest_that_cannot_be_read_discards_the_build() -> None:
    app_state = install_boot("boot-app")
    boot_epoch = current_epoch()
    env_before = dict(os.environ)

    def _read_manifest() -> Manifest:
        raise ValueError("deliberate manifest refusal")

    with pytest.raises(ValueError, match="deliberate manifest refusal") as raised:
        await build_and_swap_epoch(
            {"TAI_EPOCH_TEST_KEY": "proposed"},
            rebuild=no_rebuild,
            build_serving_app=serve_sentinel("should-not-build"),
            ownership=DeploymentOwnership(),
            read_manifest=_read_manifest,
        )

    assert is_discarded_build_failure(raised.value)
    assert app_state["app"].name == "boot-app"
    assert current_epoch() is boot_epoch
    assert dict(os.environ) == env_before


_PLUG_KEY = "TAI_EPOCHPLUG_POOL_SIZE"


def _write_plugin_package(root: Path) -> None:
    """A plugin package laid out like an in-repo provider: its manifest leaf is a plain module.

    The package ``__init__`` imports the ``settings`` sibling holding a recycle-class group, and
    the leaf ``provider`` imports it too, so re-importing the leaf leaves the sibling cached.
    """
    package = root / "epochplug"
    package.mkdir()
    (package / "__init__.py").write_text("from epochplug.settings import EpochPlugSettings  # noqa: F401\n")
    (package / "provider.py").write_text("from epochplug.settings import EpochPlugSettings  # noqa: F401\n")
    (package / "settings.py").write_text(
        "from typing import ClassVar\n"
        "from pydantic_settings import SettingsConfigDict\n"
        "from tai42_kit.settings import ReloadClass, TaiBaseSettings\n"
        "class EpochPlugSettings(TaiBaseSettings):\n"
        "    model_config = SettingsConfigDict(env_prefix='TAI_EPOCHPLUG_')\n"
        "    env_prefix_owned: ClassVar[bool] = True\n"
        "    reload_class: ClassVar[ReloadClass] = 'recycle'\n"
        "    pool_size: int = 1\n"
    )


async def test_a_group_a_discarded_build_registered_is_gone_and_registers_again_at_the_next_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_plugin_package(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    # Set through monkeypatch before any build writes it, so the key is put back as it was found.
    monkeypatch.setenv(_PLUG_KEY, "1")
    with settings_registry.registrations_kept():
        install_boot("boot-app")
        bind_respawn_class_env()

        def _import_plugin() -> None:
            register_settings_again({"epochplug"})
            import_or_reload_package("epochplug.provider")

        async def _failing_rebuild(_epoch: Epoch, _manifest: Manifest) -> None:
            _import_plugin()
            raise RuntimeError("deliberate build failure")

        async def _rebuild(_epoch: Epoch, _manifest: Manifest) -> None:
            _import_plugin()

        try:
            with pytest.raises(RuntimeError, match="deliberate build failure"):
                await build_and_swap_epoch(
                    {_PLUG_KEY: "4"},
                    rebuild=_failing_rebuild,
                    build_serving_app=serve_sentinel("should-not-build"),
                    ownership=DeploymentOwnership(),
                    read_manifest=empty_manifest,
                )
            # Neither the discarded build's group nor its binding stays.
            assert "TAI_EPOCHPLUG_" not in owned_env_prefixes()
            assert awaiting_respawn() == []
            assert _PLUG_KEY not in (settings_registry._BOUND_ENV or {})

            await build_and_swap_epoch(
                {_PLUG_KEY: "4"},
                rebuild=_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
            )
            # The cached settings sibling's body never runs again; its group registers all the same,
            # bound to the env the live generation was built under.
            assert "TAI_EPOCHPLUG_" in owned_env_prefixes()
            assert awaiting_respawn() == []
            assert _PLUG_KEY in (settings_registry._BOUND_ENV or {})

            monkeypatch.setenv(_PLUG_KEY, "9")
            assert awaiting_respawn() == [_PLUG_KEY]
        finally:
            for name in [name for name in sys.modules if name == "epochplug" or name.startswith("epochplug.")]:
                del sys.modules[name]


async def test_a_persist_that_raises_between_the_build_and_the_swap_discards_the_build() -> None:
    app_state = install_boot("boot-app")
    boot_epoch = current_epoch()
    env_before = dict(os.environ)
    closed: list[str] = []
    refused = OSError(16, "Device or resource busy")

    async def _build(epoch: Epoch) -> SentinelServingApp:
        epoch.supervisor = ClosingSupervisor(closed)  # type: ignore[assignment]
        return SentinelServingApp("should-not-serve")

    def _persist() -> None:
        assert os.environ["TAI_EPOCH_TEST_KEY"] == "proposed"
        assert current_epoch() is boot_epoch
        raise refused

    async def _settled() -> None:
        raise AssertionError("a discarded build settles nothing")

    with pytest.raises(OSError, match="Device or resource busy") as raised:
        await build_and_swap_epoch(
            {"TAI_EPOCH_TEST_KEY": "proposed"},
            persist=_persist,
            settled=_settled,
            rebuild=no_rebuild,
            build_serving_app=_build,
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
        )

    assert raised.value is refused
    assert not is_discarded_build_failure(refused)
    assert app_state["app"].name == "boot-app"
    assert current_epoch() is boot_epoch
    assert dict(os.environ) == env_before
    assert closed == ["closed"]


async def test_the_swap_follows_the_persist_and_settles_before_the_previous_generation_retires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_boot("boot-app")
    boot_epoch = current_epoch()
    order: list[tuple[str, bool]] = []

    def _step(name: str) -> None:
        order.append((name, current_epoch() is boot_epoch))

    def _persist() -> None:
        _step("persist")
        # Runs at the first await after the persist: the swap is made by then.
        asyncio.get_running_loop().call_soon(_step, "first await")

    async def _settled() -> None:
        await asyncio.sleep(0)
        _step("settled")

    async def _retire(*_args: object) -> None:
        _step("retire")

    monkeypatch.setattr(epoch_mod, "retire_epoch", _retire)
    await build_and_swap_epoch(
        {},
        persist=_persist,
        settled=_settled,
        rebuild=no_rebuild,
        build_serving_app=serve_sentinel("new-app"),
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )

    assert order == [("persist", True), ("first await", False), ("settled", False), ("retire", False)]


async def test_a_cancel_while_the_swap_settles_is_raised_after_the_retire_and_the_handlers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_boot("boot-app")
    order: list[str] = []
    settling, go_on = asyncio.Event(), asyncio.Event()

    async def _settled() -> None:
        settling.set()
        await park_until(go_on)
        order.append("settled")

    async def _retire(*_args: object) -> None:
        order.append("retire")

    async def _handlers() -> None:
        order.append("handlers")

    monkeypatch.setattr(epoch_mod, "retire_epoch", _retire)
    reload = asyncio.create_task(
        build_and_swap_epoch(
            {},
            settled=_settled,
            rebuild=no_rebuild,
            build_serving_app=serve_sentinel("new-app"),
            run_post_swap_handlers=_handlers,
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
        )
    )
    await wait_reached(settling, "the swap settling")
    reload.cancel()
    await asyncio.sleep(0)
    go_on.set()

    with pytest.raises(asyncio.CancelledError):
        await reload
    assert order == ["settled", "retire", "handlers"]


async def test_a_discarded_build_leaves_no_settings_group_and_no_declared_reader() -> None:
    install_boot("boot-app")
    groups = [group.qualname for group in registered_settings()]
    prefixes, readers = owned_env_prefixes(), env_readers()

    async def _rebuild(_epoch: Epoch, _manifest: Manifest) -> None:
        class _ProbeSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="ZZPROBE_")
            env_prefix_owned: ClassVar[bool] = True
            size: int = 1

        class _ProbeReader(BaseSettings):
            model_config = SettingsConfigDict(env_prefix="ZZREAD_")
            size: int = 1

        declare_env_reader(_ProbeReader)
        assert "ZZPROBE_" in owned_env_prefixes()
        raise RuntimeError("deliberate build failure")

    with pytest.raises(RuntimeError, match="deliberate build failure"):
        await build_and_swap_epoch(
            {},
            rebuild=_rebuild,
            build_serving_app=serve_sentinel("should-not-build"),
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
        )

    assert [group.qualname for group in registered_settings()] == groups
    assert owned_env_prefixes() == prefixes
    assert env_readers() == readers


async def test_a_failure_after_the_swap_is_not_a_discarded_build() -> None:
    app_state = install_boot("boot-app")

    async def _failing_handlers() -> None:
        raise RuntimeError("deliberate handler failure")

    with pytest.raises(RuntimeError, match="deliberate handler failure") as raised:
        await build_and_swap_epoch(
            {"K": "v"},
            rebuild=no_rebuild,
            build_serving_app=serve_sentinel("new-app"),
            run_post_swap_handlers=_failing_handlers,
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
        )

    assert app_state["app"].name == "new-app"
    assert not is_discarded_build_failure(raised.value)


async def test_route_audit_failure_in_rebuild_keeps_old_epoch_serving(monkeypatch: pytest.MonkeyPatch) -> None:
    # A rebuild whose route re-import dropped a plugin still declared in the manifest
    # fails the epoch build LOUDLY through the route audit, so the atomic swap never
    # installs a route-dropping epoch — the previous epoch keeps serving.
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response

    from tai42_skeleton.app.route_registry import EpochRouteAuditError, RouteOwner, RouteRegistry

    registry = RouteRegistry()
    stage_in_place_of_the_route_registry(monkeypatch, registry)
    owner = RouteOwner(kind="plugin", owner_ref="acme/one", item_name="web")

    async def _plugin_handler(request: Request) -> Response:
        return JSONResponse({"data": {}})

    # The plugin's route serves in the live (committed) generation.
    registry.record(
        path="/api/acme/one/ping",
        methods=["GET"],
        name=None,
        handler=_plugin_handler,
        summary="s",
        tags=["t"],
        authed=False,
        request_model=None,
        response_model=None,
        no_body_reason="test fixture: response body not under test",
        owner=owner,
        public=True,
        door=TEST_ROUTES_DOOR.name,
    )

    app_state = install_boot("boot-app")
    boot_epoch = current_epoch()

    async def _rebuild(_epoch: Epoch, _manifest: Manifest) -> None:
        # The re-import left the plugin's route module cached, so the staged generation
        # dropped its route while the manifest still declares it — the audit raises.
        registry.reset_generation()
        registry.audit_plugin_routes_preserved({owner})

    with pytest.raises(EpochRouteAuditError, match="acme/one:web"):
        await build_and_swap_epoch(
            {"K": "v"},
            rebuild=_rebuild,
            build_serving_app=serve_sentinel("should-not-build"),
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
        )

    # Old surface still serving: the slot and the current-epoch pointer are untouched.
    assert app_state["app"].name == "boot-app"
    assert current_epoch() is boot_epoch


# -- successful build + swap --------------------------------------------------


async def test_successful_build_flips_slot_and_epoch_pointer() -> None:
    app_state = install_boot("boot-app")
    boot_epoch = current_epoch()

    new = await build_and_swap_epoch(
        {"TAI_EPOCH_LIVE": "yes"},
        rebuild=no_rebuild,
        build_serving_app=serve_sentinel("new-app"),
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )

    assert current_epoch() is new
    assert current_epoch() is not boot_epoch
    assert app_state["app"].name == "new-app"
    # The new generation's number advanced past the boot generation.
    assert new.number == boot_epoch.number + 1


async def test_env_applied_on_build_stays_live_on_success() -> None:
    install_boot("boot-app")
    os.environ.pop("TAI_EPOCH_STAYS", None)

    await build_and_swap_epoch(
        {"TAI_EPOCH_STAYS": "live-value"},
        rebuild=no_rebuild,
        build_serving_app=serve_sentinel("new-app"),
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )

    assert os.environ["TAI_EPOCH_STAYS"] == "live-value"
    del os.environ["TAI_EPOCH_STAYS"]


async def test_removed_key_reconciled_across_builds() -> None:
    install_boot("boot-app")
    os.environ.pop("TAI_EPOCH_DROPPED", None)

    await build_and_swap_epoch(
        {"TAI_EPOCH_DROPPED": "first"},
        rebuild=no_rebuild,
        build_serving_app=serve_sentinel("a"),
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )
    assert os.environ["TAI_EPOCH_DROPPED"] == "first"

    # A second build whose proposed env omits the previously-loaded key drops it.
    await build_and_swap_epoch(
        {"TAI_EPOCH_OTHER": "second"},
        rebuild=no_rebuild,
        build_serving_app=serve_sentinel("b"),
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )
    assert "TAI_EPOCH_DROPPED" not in os.environ
    assert os.environ["TAI_EPOCH_OTHER"] == "second"
    del os.environ["TAI_EPOCH_OTHER"]


# -- per-epoch drain -----------------------------------------------------------


async def test_retire_cancels_periodic_loops_and_calls_drain_epoch(monkeypatch: pytest.MonkeyPatch) -> None:
    app_state = install_boot("boot-app")
    boot_epoch = current_epoch()

    cancelled: list[str] = []

    async def _cancel_reprobe() -> None:
        cancelled.append("reprobe")

    async def _cancel_advisories() -> None:
        cancelled.append("advisories")

    boot_epoch.register_periodic_loop(_cancel_reprobe)
    boot_epoch.register_periodic_loop(_cancel_advisories)

    drained_epochs: list[int] = []

    async def _fake_drain_epoch(number: int, deadline: float) -> None:
        drained_epochs.append(number)

    drained_supervisors: list[float] = []

    async def _fake_drain_supervisors(
        deadline: float | None = None, *, epoch: int | None = None, reason: str = "", exclude: object = ()
    ) -> None:
        drained_supervisors.append(deadline if deadline is not None else -1.0)

    monkeypatch.setattr(epoch_retire_mod, "drain_epoch", _fake_drain_epoch)
    monkeypatch.setattr("tai42_skeleton.operations.tool_runs.drain_supervisors", _fake_drain_supervisors)

    retired_number = boot_epoch.number
    await build_and_swap_epoch(
        {"K": "v"},
        rebuild=no_rebuild,
        build_serving_app=serve_sentinel("new-app"),
        drain_deadline=0.01,
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )

    assert app_state["app"].name == "new-app"
    assert set(cancelled) == {"reprobe", "advisories"}
    assert drained_epochs == [retired_number]
    assert drained_supervisors == [0.01]


@pytest.mark.usefixtures("process_app_bound")
def test_a_retire_whose_three_drains_each_use_most_of_the_budget_fits_the_drain_floor(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The retire's legal spend is three sequential drains, each bounded by the drain budget.

    An in-flight request, the supervisors' terminal writes and the retired pool's leases each
    finish at 0.8 of the budget: every drain finishes legally, in sequence, and the whole retire
    fits ``retire_drain_floor_seconds(budget)`` with no overrun logged. A drain bounded tighter
    than the budget would log an overrun; a fourth drain would overrun the floor.

    The retire runs on a virtual clock, so every step takes exactly its loop time and the
    measure does not depend on how loaded the host is.
    """
    import logging

    from tai42_skeleton.app.epoch_retire import retire_drain_floor_seconds

    budget = 1.0
    step = 0.8 * budget
    retire_durations: list[float] = []
    in_flight_drains: list[float] = []

    async def _scenario() -> None:
        loop = asyncio.get_running_loop()
        install_boot("boot-app")
        boot = current_epoch()
        boot.admit()  # an ordinary in-flight request of the retiring generation

        async def _finish_the_request() -> None:
            await asyncio.sleep(step)
            boot.release()

        finishers: list[asyncio.Task[None]] = []
        drain_in_flight = boot._drain_in_flight

        async def _request_finishes_inside_its_drain(deadline: float, **kwargs: bool) -> bool:
            # The request runs 0.8 of the budget from the moment its drain starts waiting.
            if not finishers:
                finishers.append(asyncio.create_task(_finish_the_request()))
            start = loop.time()
            try:
                return await drain_in_flight(deadline, **kwargs)
            finally:
                in_flight_drains.append(loop.time() - start)

        monkeypatch.setattr(boot, "_drain_in_flight", _request_finishes_inside_its_drain)

        async def _supervisors_write_their_terminals(
            deadline: float | None = None, *, epoch: int | None = None, reason: str = "", exclude: object = ()
        ) -> None:
            assert deadline == budget
            await asyncio.sleep(step)

        async def _pool_leases_return(number: int, deadline: float) -> None:
            assert deadline == budget
            await asyncio.sleep(step)

        monkeypatch.setattr(epoch_retire_mod, "drain_epoch", _pool_leases_return)
        monkeypatch.setattr("tai42_skeleton.operations.tool_runs.drain_supervisors", _supervisors_write_their_terminals)

        retire = epoch_mod.retire_epoch

        async def _timed_retire(old: Epoch, retired: int, deadline: float | None) -> None:
            start = loop.time()
            try:
                await retire(old, retired, deadline)
            finally:
                retire_durations.append(loop.time() - start)

        monkeypatch.setattr(epoch_mod, "retire_epoch", _timed_retire)

        with caplog.at_level(logging.WARNING):
            await build_and_swap_epoch(
                {"K": "v"},
                rebuild=no_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                drain_deadline=budget,
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
            )
        await asyncio.gather(*finishers)
        assert boot.in_flight == 0

    run_on_virtual_clock(_scenario)

    assert retire_drain_floor_seconds(budget) == 3 * budget
    assert len(retire_durations) == 1
    assert retire_durations[0] <= retire_drain_floor_seconds(budget), "the retire overran the drain floor"
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert in_flight_drains == [pytest.approx(step)], "the in-flight drain did not wait out the request"
    assert retire_durations[0] == pytest.approx(3 * step), "the three drains did not run in sequence"


async def test_admission_counter_tracks_in_flight() -> None:
    ep = Epoch(number=current_client_epoch())
    assert ep.in_flight == 0

    served: list[str] = []

    async def _inner(scope, receive, send) -> None:
        # An HTTP request counts one in-flight mid-dispatch; a non-HTTP scope passes
        # through uncounted.
        assert ep.in_flight == (1 if scope["type"] == "http" else 0)
        served.append(scope["type"])

    wrapper = EpochAdmissionApp(_inner, ep)  # type: ignore[arg-type]
    await wrapper({"type": "http"}, None, None)  # type: ignore[arg-type]
    assert ep.in_flight == 0
    assert served == ["http"]

    # A non-HTTP scope passes through uncounted.
    await wrapper({"type": "lifespan"}, None, None)  # type: ignore[arg-type]
    assert ep.in_flight == 0


async def test_drain_in_flight_bounded_by_budget() -> None:
    ep = Epoch(number=current_client_epoch())
    ep.admit()  # a request that never releases within the budget
    assert ep.in_flight == 1
    # Bounded: returns after the budget rather than blocking forever.
    await ep._drain_in_flight(0.01)
    assert ep.in_flight == 1


async def test_a_drain_exempt_stream_does_not_block_the_retire_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stream that exempted itself from its generation's in-flight drain (the interactions
    inbox SSE — it never completes on its own) does not hold the generation in-flight, so a
    bus-driven retire reads it idle and returns promptly, and the session-manager close still
    fires SYNCHRONOUSLY. (This test admits then exempts, so the epoch is idle by the
    retire — it pins that the exemption RELEASED the slot; it does NOT by itself distinguish a
    synchronous drain from a deferred one. That ordering — a NON-exempt request is WAITED for
    before ``aclose`` — is pinned by ``test_a_non_exempt_in_flight_request_is_drained_before_aclose``.)"""
    install_boot("boot-app")
    boot = current_epoch()
    closed: list[str] = []

    boot.supervisor = ClosingSupervisor(closed)  # type: ignore[assignment]
    boot.admit()  # the SSE request, admitted on this generation
    token = admission_mod._admission.set(admission_mod.Admission(epoch=boot, kind="served_request"))
    try:
        state = admission_mod._admission.get()
        admission_mod.mark_current_request_drain_exempt()
    finally:
        admission_mod._admission.reset(token)
    # Exempting released the request's in-flight slot, so the generation reads idle to the drain.
    assert state is not None
    assert state.slot_released is True
    assert boot.in_flight == 0

    drains = _time_drains(monkeypatch, boot)
    await build_and_swap_epoch(
        {"K": "v"},
        rebuild=no_rebuild,
        build_serving_app=serve_sentinel("new-app"),
        drain_deadline=5.0,
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )
    # The retire's drain read the generation idle (the exempt slot was released) and returned
    # well inside its budget; a still-counted in-flight request would instead be WAITED for
    # until the budget ran out (next test). The session-manager close fired sync.
    assert len(drains) == 1
    assert drains[0] < 5.0, "the drain-exempt stream stalled the retire's drain"
    assert closed == ["closed"], "the retire did not close the old lifespan synchronously"


@in_virtual_time
async def test_a_non_exempt_in_flight_request_is_drained_before_aclose() -> None:
    """A NORMAL in-flight request (an MCP tool call / a sync REST tool run) is NOT exempt: the
    bus-driven retire DRAINS it — waits for it to finish — BEFORE ``aclose``ing the lifespan, so
    its transport is never severed mid-response. Proven by ``aclose`` running only AFTER it
    releases (the "in-flight sync tool run completes on the old epoch" contract)."""
    import asyncio

    install_boot("boot-app")
    boot = current_epoch()
    order: list[str] = []

    boot.supervisor = ClosingSupervisor(order, "aclose")  # type: ignore[assignment]
    boot.admit()  # a normal request, in flight and NOT exempt

    async def _finish_shortly() -> None:
        await asyncio.sleep(0.2)
        order.append("released")
        boot.release()

    finisher = asyncio.create_task(_finish_shortly())
    await build_and_swap_epoch(
        {"K": "v"},
        rebuild=no_rebuild,
        build_serving_app=serve_sentinel("new-app"),
        drain_deadline=5.0,
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )
    await finisher
    assert order == ["released", "aclose"], f"a non-exempt request was not drained before aclose: {order}"


async def test_admission_wrapper_releases_an_exempt_stream_exactly_once() -> None:
    """The admission wrapper must NOT release an exempt stream's slot a second time at request
    end (the exemption already released it): a double release would drop the count below the
    real in-flight work and let a retire force-close under it."""
    install_boot("boot-app")
    boot = current_epoch()
    boot.admit()  # request A: a normal request still in flight

    async def _sse_app(scope, receive, send) -> None:
        admission_mod.mark_current_request_drain_exempt()  # request B (the SSE) exempts itself

    await EpochAdmissionApp(_sse_app, boot)({"type": "http"}, None, None)  # type: ignore[arg-type]
    # B released its slot exactly once; the wrapper did NOT release again, so A's slot survives.
    assert boot.in_flight == 1
    boot.release()  # cleanup A


@in_virtual_time
async def test_exemption_takes_effect_through_a_real_streaming_response() -> None:
    """PIN the fix against the REAL production path. The other exemption tests hand-set the
    ``_admission`` ContextVar or call the exempt in the wrapper's own frame — but in production
    the exempt call runs INSIDE a ``StreamingResponse`` body, which Starlette iterates in a
    CHILD task (uvicorn's ASGI spec_version 2.3 branch). The whole fix therefore rests on (a) the
    admission ContextVar propagating INTO that child task and (b) the shared ``Admission``
    mutation flowing back to the wrapper's frame. A future Starlette/uvicorn/middleware change
    that ran the body in a context the mark could not reach would silently no-op the exemption
    and every hand-set test would still pass — this one would fail. It drives a REAL
    ``StreamingResponse`` through ``EpochAdmissionApp`` and asserts the generation reads IDLE
    (drain returns at once) while the stream is STILL open."""
    import asyncio

    from starlette.responses import StreamingResponse

    ep = Epoch(number=current_client_epoch())
    exempted = asyncio.Event()
    unblock = asyncio.Event()

    async def _body():
        yield b"data: backlog\n\n"  # a first (backlog) frame
        # Commit to the never-completing tail: exempt from the retire drain. THIS is the call
        # whose ContextVar reach + shared-object write-back the test pins on the real path.
        mark_current_request_drain_exempt()
        exempted.set()
        await unblock.wait()  # the infinite tail — held open while the assertions run
        yield b": keepalive\n\n"

    async def _app(scope, receive, send) -> None:
        await StreamingResponse(_body(), media_type="text/event-stream")(scope, receive, send)

    async def _receive():
        await asyncio.Event().wait()  # never disconnects; cancelled when the body finishes
        return {"type": "http.disconnect"}

    async def _send(_message) -> None:
        return None

    scope = {"type": "http", "method": "GET", "path": "/api/interactions/stream", "http_version": "1.1", "headers": []}
    served = asyncio.create_task(EpochAdmissionApp(_app, ep)(scope, _receive, _send))  # type: ignore[arg-type]
    try:
        await asyncio.wait_for(exempted.wait(), timeout=WAIT_TIMEOUT_S)
        # The stream is STILL open (blocked on ``unblock``) yet the generation reads IDLE — the
        # exempt reached the epoch THROUGH THE REAL CHILD-TASK PATH. A no-op exempt (ContextVar
        # not propagating) would leave ``in_flight == 1`` and this would fail.
        assert ep.in_flight == 0, "the exemption did not reach the epoch through the real streaming path"
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await ep._drain_in_flight(5.0)  # returns at once (idle), not after the 5s budget
        assert loop.time() - t0 == 0, "the retire drain waited on the exempt stream"
    finally:
        unblock.set()
        await cancel_and_wait(served)


def test_cancel_periodic_loops_bounded_by_budget() -> None:
    """A periodic loop whose cancel-await WEDGES (e.g. an outbound-HTTP poll blocking on
    its client close during the cancellation unwind) must NOT hang the synchronous retire
    — and with it a door-driven reload's own request. Each cancel is bounded by the drain
    budget; an overrun is abandoned so the retire makes progress.

    The cancel runs on a virtual clock, so its wait is exactly its loop time, however loaded
    the host is, and an unbounded cancel reaches the outer timeout instead of hanging."""
    budget = 0.05
    spent: list[float] = []

    async def _scenario() -> None:
        ep = Epoch(number=current_client_epoch())

        async def _wedged_cancel() -> None:
            await asyncio.Event().wait()  # never set — a cancel-await that never completes

        ep.register_periodic_loop(_wedged_cancel)
        loop = asyncio.get_running_loop()
        start = loop.time()
        # Bounded: returns after the budget, abandoning the wedged cancel, rather than
        # wedging the retire forever.
        async with asyncio.timeout(20 * budget):
            await ep._cancel_periodic_loops(budget)
        spent.append(loop.time() - start)

    run_on_virtual_clock(_scenario)
    assert spent == [pytest.approx(budget)], "a wedged periodic-loop cancel was not bounded by the budget"


# The drain budget of the reload that defers its retire to a background tail.
_DEFERRED_DRAIN_BUDGET_S = 5.0


async def test_reload_over_session_manager_defers_supervisor_close(monkeypatch: pytest.MonkeyPatch) -> None:
    """A door-driven reload — its own request still admitted on the retiring epoch, e.g. an
    MCP tool call served by that epoch's FastMCP session manager — must NOT ``aclose`` the
    old lifespan while that request is in flight: doing so tears down the transport
    delivering the tool's own response and the client hangs. ``build_and_swap`` must return
    promptly (the drain + close are DEFERRED, not awaited), the old session manager must
    stay live while the driver is in flight, and the deferred task closes it only once the
    driver's request has finished (its response flushed)."""
    install_boot("boot-app")
    boot = current_epoch()
    closed: list[str] = []
    boot.supervisor = ClosingSupervisor(closed)  # type: ignore[assignment]
    swapped = asyncio.Event()
    answer = asyncio.Event()
    drains = _time_drains(monkeypatch, boot)

    async def _driver() -> None:
        async with reload_gate.driving():
            await build_and_swap_epoch(
                {"TAI_EPOCH_DRIVER": "v"},
                rebuild=no_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                drain_deadline=_DEFERRED_DRAIN_BUDGET_S,
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
            )
        swapped.set()
        await park_until(answer)

    request = served_request(boot, _driver)
    try:
        await poll_until(lambda: swapped.is_set() or request.done())
        assert swapped.is_set(), f"the driven reload did not swap: {request}"
        # Returned with the drain + close deferred to a task still running, not awaited on the
        # driving request...
        [deferred] = epoch_retire_mod._deferred_retire_tasks
        assert not deferred.done(), "reload awaited the drain on its own driving request"
        # ...and did NOT close the session manager serving the still-in-flight driver.
        assert closed == [], "reload aclose()d the session manager serving its own driving request"
        answer.set()  # the driver finishes (its response flushed) -> the deferred task closes
        try:
            async with asyncio.timeout(WAIT_TIMEOUT_S):
                await request
                await deferred
        except TimeoutError:
            pytest.fail(
                f"the deferred retire did not finish within {WAIT_TIMEOUT_S} s of the driver answering: "
                f"in flight {boot.in_flight}, engaged {boot.engaged}, gate waiters {boot.gate_waiters}"
            )
        assert closed == ["closed"]
        assert drains
        assert max(drains) < _DEFERRED_DRAIN_BUDGET_S, "the deferred drain ran out its budget"
    finally:
        answer.set()
        os.environ.pop("TAI_EPOCH_DRIVER", None)


async def test_a_driver_answering_past_the_drain_budget_keeps_its_transport(caplog: pytest.LogCaptureFixture) -> None:
    """The driving request answers long after the drain budget (a fleet reload waits for its
    siblings' replies after its own swap): its session manager stays open until it has
    answered, and the drain never reports it as a straggler."""
    import logging

    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    budget = 0.05

    async def _driver() -> None:
        async with reload_gate.driving():
            await build_and_swap_epoch(
                {"TAI_EPOCH_DRIVER": "v"},
                rebuild=no_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                drain_deadline=budget,
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
            )
        await asyncio.sleep(budget * 10)  # the fleet wait, ten drain budgets long
        log.append("answered")

    try:
        with caplog.at_level(logging.ERROR):
            await served_request(boot, _driver)
            await deferred_tails_finished()
    finally:
        os.environ.pop("TAI_EPOCH_DRIVER", None)
    assert log == ["answered", "closed"], f"the retire closed the transport under its driver: {log}"
    assert DRAIN_ERROR not in caplog.text


async def test_a_request_waiting_on_the_gate_is_never_severed() -> None:
    """A door request of the retiring generation that waits on the gate while a bus-delivered
    reload holds it (it passed the gate's entry check just before) is not severed by that
    reload's retire: the retire defers its close, lets the gate turn over, and the waiter
    runs its own gated body and answers before the transports close."""
    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]

    async def _waiter() -> None:
        async with reload_gate.driving():
            log.append("waiter ran its gated body")
        await asyncio.sleep(0.05)
        log.append("waiter answered")

    async with reload_gate.synchronized():  # the bus-delivered reload, no request of its own
        request = served_request(boot, _waiter)
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while not boot.waiting:
                await asyncio.sleep(0)
        await build_and_swap_epoch(
            {},
            rebuild=no_rebuild,
            build_serving_app=serve_sentinel("new-app"),
            drain_deadline=0.05,
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
        )
        assert log == [], "the retire closed (or let run) before the gate turned over"
    await request
    await deferred_tails_finished()
    assert log == ["waiter ran its gated body", "waiter answered", "closed"]


async def test_a_request_waiting_on_a_recorded_lock_held_outside_the_generation_is_never_severed() -> None:
    """A request of the retiring generation waits on a recorded lock whose holder is no request
    of that generation, so nothing of the generation is in flight or driving once the gate turns
    over: the deferred tail waits for that wait to end, without holding the loop, and closes only
    after the waiter answered."""
    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    lock = ProcessLock()
    let_go = asyncio.Event()

    async def _waiter() -> None:
        async with hold_recorded(lock.held()):
            log.append("waiter held the lock")
        log.append("waiter answered")

    async def _held_outside_the_generation() -> None:
        async with lock.held():
            await park_until(let_go)

    # Held by work that is no request of the boot generation.
    holder = asyncio.create_task(_held_outside_the_generation())
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while not lock.locked:
            await asyncio.sleep(0)
    try:
        async with reload_gate.synchronized():  # the bus-delivered reload, no request of its own
            request = served_request(boot, _waiter)
            async with asyncio.timeout(WAIT_TIMEOUT_S):
                while not boot.waiting:
                    await asyncio.sleep(0)
            await build_and_swap_epoch(
                {},
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
                rebuild=no_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                drain_deadline=0.05,
            )
        assert log == [], "the retire closed (or let run) before the lock was released"
    finally:
        let_go.set()
        await holder
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await request
        await asyncio.gather(*epoch_retire_mod._deferred_retire_tasks)
    assert log == ["waiter held the lock", "waiter answered", "closed"]


@pytest.mark.usefixtures("process_app_bound")
async def test_a_request_in_a_recorded_wait_past_the_drain_budget_is_never_severed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A request of the retiring generation that waits, in a recorded wait, on work outside the
    process (a queued job whose change drove this reload) is not counted against the drain
    budget while it waits: the retire defers its close, and the request answers on its own
    transport once the wait ends, however long past the budget that is."""
    import logging

    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    budget = 0.05
    job_done = asyncio.Event()

    async def _waiter() -> None:
        async with tai42_app.lifecycle.waiting_on_fleet_work():
            assert boot.in_flight == 0, "a recorded wait still counts against the drain budget"
            await park_until(job_done)
        log.append("waiter answered")

    with caplog.at_level(logging.ERROR):
        request = served_request(boot, _waiter)
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while not boot.waiting:
                await asyncio.sleep(0)
        async with reload_gate.synchronized():  # the bus-delivered reload, no request of its own
            await build_and_swap_epoch(
                {},
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
                rebuild=no_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                drain_deadline=budget,
            )
        await asyncio.sleep(budget * 4)
        assert log == [], "the retire closed the transport under a request in a recorded wait"
        job_done.set()
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await request
            await asyncio.gather(*epoch_retire_mod._deferred_retire_tasks)
    assert log == ["waiter answered", "closed"]
    assert DRAIN_ERROR not in caplog.text


async def test_an_engaged_retire_drains_its_client_pools_only_after_the_recorded_wait_and_the_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request in a recorded wait may hold a lease on the retired generation's client pools
    for the whole wait (a backend's result wait on its queue connection): the retire neither
    waits on that lease nor closes those pools while the wait lasts. The deferred tail closes
    the transports, then drains the retired client pools, then arms the certification."""
    install_boot("boot-app")
    boot = current_epoch()
    retired_number = boot.number
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    job_done = asyncio.Event()

    async def _record_pool_drain(number: int, deadline: float) -> None:
        log.append(f"pools of {number} drained")

    arm_certification = epoch_retire_mod.arm_retired_generation_certification

    def _record_certification(old: Epoch, retired: int) -> None:
        log.append(f"{retired} certified")
        arm_certification(old, retired)

    monkeypatch.setattr(epoch_retire_mod, "drain_epoch", _record_pool_drain)
    monkeypatch.setattr(epoch_retire_mod, "arm_retired_generation_certification", _record_certification)

    async def _waiter() -> None:
        async with recorded_wait():
            await park_until(job_done)
        log.append("waiter answered")

    request = served_request(boot, _waiter)
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while not boot.waiting:
            await asyncio.sleep(0)
    async with reload_gate.synchronized():  # the bus-delivered reload, no request of its own
        await build_and_swap_epoch(
            {},
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
            rebuild=no_rebuild,
            build_serving_app=serve_sentinel("new-app"),
            drain_deadline=0.05,
        )
    [tail] = epoch_retire_mod.deferred_retires()
    assert log == [], "the retire drained or closed the client pools under a request in a recorded wait"
    job_done.set()
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await request
        await tail
    assert log == [
        "waiter answered",
        "closed",
        f"pools of {retired_number} drained",
        f"{retired_number} certified",
    ]


async def test_a_recorded_wait_off_a_request_records_nothing() -> None:
    """Off a served request and a supervised run (a backend job's nested call) the recorded wait
    is a plain span: nothing of the generation is engaged while it runs."""
    install_boot("boot-app")
    boot = current_epoch()
    async with recorded_wait() as party:
        assert party.admission is None
        assert party.task is None
        assert not boot.engaged
    assert not boot.engaged


async def test_a_recorded_wait_ends_when_its_body_raises() -> None:
    """A wait whose body fails stops waiting: the request is ordinary in-flight work again."""
    install_boot("boot-app")
    boot = current_epoch()

    seen_waiting: list[bool] = []

    async def _failing_wait() -> None:
        async with recorded_wait():
            seen_waiting.append(bool(boot.waiting))
            raise RuntimeError("job failed")

    async def _waiter() -> None:
        with pytest.raises(RuntimeError, match="job failed"):
            await _failing_wait()
        assert seen_waiting == [True]
        assert not boot.waiting
        assert boot.in_flight == 1

    await served_request(boot, _waiter)
    assert not boot.engaged


@pytest.mark.parametrize("held_past_budget", [False, True], ids=["within-budget", "past-budget"])
async def test_a_pass_through_waiter_is_ordinary_work_once_the_gate_turns_over(
    held_past_budget: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """A request that only waits a reload out (``synchronized``) is never severed while it
    waits; once it holds the gate it is ordinary in-flight work, which the drain budget bounds."""
    import logging

    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    budget = 0.1
    release = asyncio.Event()

    async def _lookup() -> None:
        async with reload_gate.synchronized():
            log.append("waited the reload out")
        await park_until(release)
        log.append("answered")

    with caplog.at_level(logging.ERROR):
        async with reload_gate.synchronized():
            request = served_request(boot, _lookup)
            async with asyncio.timeout(WAIT_TIMEOUT_S):
                while not boot.waiting:
                    await asyncio.sleep(0)
            await build_and_swap_epoch(
                {},
                rebuild=no_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                drain_deadline=budget,
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
            )
        if held_past_budget:
            await deferred_tails_finished()
            release.set()
            await request
            assert log == ["waited the reload out", "closed", "answered"]
            assert f"1 unit(s) of work {DRAIN_ERROR}" in caplog.text
        else:
            await asyncio.sleep(0)
            release.set()
            await request
            await deferred_tails_finished()
            assert log == ["waited the reload out", "answered", "closed"]
            assert DRAIN_ERROR not in caplog.text


async def test_the_supervised_run_driving_a_reload_survives_its_own_retire() -> None:
    """A background run (a tool-run supervisor) that dispatches the reload is not cancelled by
    the supervisor drain of the retire it drives: it completes and records its real outcome."""
    from tai42_skeleton.operations.tool_runs import supervisor as supervisor_mod

    install_boot("boot-app")
    boot = current_epoch()
    outcome: list[str] = []

    async def _unrelated_gated_body() -> None:
        """An unrelated gated body the run enters before it drives the reload."""

    async def _supervised_reload() -> None:
        await reload_gate.run(_unrelated_gated_body, reimports=False)
        async with reload_gate.driving():
            await build_and_swap_epoch(
                {},
                rebuild=no_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                drain_deadline=0.5,
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
            )
        await asyncio.sleep(0)  # the reload's tail (its fleet wait) runs after the swap
        outcome.append("completed")

    task = asyncio.create_task(_supervised_reload())
    supervisor_mod._enroll_supervisor(task)
    task.add_done_callback(supervisor_mod._discard_supervisor)
    try:
        await task
    except asyncio.CancelledError as exc:
        outcome.append(f"cancelled: {exc}")
    assert current_epoch() is not boot
    assert outcome == ["completed"]
    [tail] = epoch_retire_mod.deferred_retires()
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await tail
    assert not boot.driving_tasks


async def test_a_task_holding_a_finished_requests_context_drives_nothing() -> None:
    """A task that copied a request's context and outlived it (an MCP session's server task, a
    run spawned from a request) acts for no request: entering the gate releases no slot a
    second time and records nothing as driving, so the in-flight count stays exact."""
    install_boot("boot-app")
    boot = current_epoch()
    copied: list[contextvars.Context] = []

    async def _request_body() -> None:
        copied.append(contextvars.copy_context())

    await served_request(boot, _request_body)
    boot.admit()  # another request, still in flight
    entered: list[bool] = []

    async def _later() -> None:
        async with reload_gate.driving():
            entered.append(True)

    await asyncio.get_running_loop().create_task(_later(), context=copied[0])
    assert entered == [True]
    assert boot.driving == set()
    assert boot.in_flight == 1
    boot.release()


# -- stateful-session termination at swap --------------------------------------


async def test_retire_closes_the_previous_generations_serving_lifespan() -> None:
    """The swap retires the old generation by ``aclose()``-ing its FastMCP lifespan
    supervisor, which terminates every live transport — no handoff."""
    app_state = install_boot("boot-app")
    boot_epoch = current_epoch()

    closed: list[str] = []

    boot_epoch.supervisor = ClosingSupervisor(closed)  # type: ignore[assignment]

    await build_and_swap_epoch(
        {"K": "v"},
        rebuild=no_rebuild,
        build_serving_app=serve_sentinel("new-app"),
        drain_deadline=0.01,
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )

    # The retired generation's serving lifespan was closed (its transports terminated).
    assert closed == ["closed"]
    assert app_state["app"].name == "new-app"


async def test_a_reload_cancelled_after_the_build_finished_closes_the_new_generations_lifespan() -> None:
    """The reload is cancelled after the new generation's build finished (its lifespan
    entered) but before the reload resumed: the discard closes that lifespan, so no started
    generation is left running behind the still-serving previous one."""
    import asyncio
    from contextlib import asynccontextmanager

    from tai42_skeleton.app.sub_mcp_lifespan import SubAppLifespan

    app_state = install_boot("boot-app")
    boot_epoch = current_epoch()
    built = asyncio.Event()
    lifespan_exited = asyncio.Event()

    class _LifespanApp:
        @asynccontextmanager
        async def lifespan(self, _app):
            try:
                yield
            finally:
                lifespan_exited.set()

    async def _build(epoch: Epoch) -> SentinelServingApp:
        supervisor = SubAppLifespan(_LifespanApp())  # type: ignore[arg-type]
        await supervisor.start()
        epoch.supervisor = supervisor
        # The waiter below wakes before the reload does: the build sets the event and
        # then finishes, so the reload's wake-up is queued behind the test's.
        built.set()
        return SentinelServingApp("new-app")

    reload = asyncio.create_task(
        build_and_swap_epoch(
            {"TAI_EPOCH_CANCELLED": "v"},
            rebuild=no_rebuild,
            build_serving_app=_build,
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
        )
    )
    await wait_reached(built, "the new generation's build")
    reload.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reload

    assert lifespan_exited.is_set()
    assert app_state["app"].name == "boot-app"
    assert current_epoch() is boot_epoch
    assert "TAI_EPOCH_CANCELLED" not in os.environ


@pytest.mark.parametrize("cancelled_in", ["retire", "handlers"])
async def test_a_reload_cancelled_after_the_swap_runs_the_post_swap_handlers_then_ends_cancelled(
    cancelled_in: str,
) -> None:
    """The new generation serves already, so its loops start and the previous generation is
    closed whatever ends the reload; the cancel is raised after them."""
    app_state = install_boot("boot-app")
    boot_epoch = current_epoch()
    closed: list[str] = []
    boot_epoch.supervisor = ClosingSupervisor(closed)  # type: ignore[assignment]
    reached, resume = asyncio.Event(), asyncio.Event()
    handlers_ran: list[Epoch] = []

    async def _old_loop_cancel() -> None:
        if cancelled_in == "retire":
            reached.set()
            await park_until(resume)

    async def _handlers() -> None:
        if cancelled_in == "handlers":
            reached.set()
            await park_until(resume)
        handlers_ran.append(current_epoch())

    boot_epoch.register_periodic_loop(_old_loop_cancel)
    reload = asyncio.create_task(
        build_and_swap_epoch(
            {"K": "v"},
            rebuild=no_rebuild,
            build_serving_app=serve_sentinel("new-app"),
            run_post_swap_handlers=_handlers,
            drain_deadline=WAIT_TIMEOUT_S,
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
        )
    )
    await wait_reached(reached, f"the reload's {cancelled_in}")
    reload.cancel()
    await asyncio.sleep(0)
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await reload

    assert app_state["app"].name == "new-app"
    assert closed == ["closed"]
    assert handlers_ran == [current_epoch()]
    assert current_epoch() is not boot_epoch


async def test_a_build_failing_after_its_lifespan_entered_closes_that_lifespan() -> None:
    """A build that entered its generation's lifespan and then failed: the discard closes it."""
    app_state = install_boot("boot-app")
    closed: list[str] = []

    async def _build(epoch: Epoch) -> SentinelServingApp:
        epoch.supervisor = ClosingSupervisor(closed)  # type: ignore[assignment]
        raise RuntimeError("deliberate failure after the lifespan entered")

    with pytest.raises(RuntimeError, match="after the lifespan entered"):
        await build_and_swap_epoch(
            {"K": "v"},
            rebuild=no_rebuild,
            build_serving_app=_build,
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
        )

    assert closed == ["closed"]
    assert app_state["app"].name == "boot-app"


# -- the proof build a non-member gives a profile apply -------------------------


async def test_a_proven_build_is_discarded_with_the_live_epoch_untouched(caplog: pytest.LogCaptureFixture) -> None:
    from tai42_skeleton.app.epoch import build_and_discard_epoch

    app_state = install_boot("boot-app")
    boot_epoch = current_epoch()
    client_epoch = current_client_epoch()
    os.environ["TAI_EPOCH_TEST_EXISTING"] = "old"
    env_before = dict(os.environ)
    loaded_before = set(applied_env._loaded_env_keys)
    seen: list[str] = []
    closed: list[str] = []

    order: list[tuple[str, str | None]] = []

    async def _settled() -> None:
        order.append(("settled", os.environ.get("TAI_EPOCH_TEST_KEY")))

    async def _rebuild(_epoch: Epoch, _manifest: Manifest) -> None:
        seen.append(os.environ["TAI_EPOCH_TEST_KEY"])

    async def _build(epoch: Epoch) -> SentinelServingApp:
        epoch.supervisor = ClosingSupervisor(closed)  # type: ignore[assignment]
        return SentinelServingApp("proven")

    with caplog.at_level("ERROR"):
        await build_and_discard_epoch(
            {"TAI_EPOCH_TEST_KEY": "proposed"},
            rebuild=_rebuild,
            build_serving_app=_build,
            persist=lambda: order.append(("persist", os.environ.get("TAI_EPOCH_TEST_KEY"))),
            settled=_settled,
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
        )

    assert seen == ["proposed"]
    # Stored over the proven build, settled once the build is discarded.
    assert order == [("persist", "proposed"), ("settled", None)]
    assert app_state["app"].name == "boot-app"
    assert current_epoch() is boot_epoch
    assert current_client_epoch() == client_epoch
    assert dict(os.environ) == env_before
    assert applied_env._loaded_env_keys == loaded_before
    assert epoch_mod.epoch_being_built() is None
    assert closed == ["closed"]
    assert [r for r in caplog.records if r.levelname == "ERROR"] == []

    del os.environ["TAI_EPOCH_TEST_EXISTING"]


async def test_a_proof_build_that_fails_raises_and_discards_like_the_swap_form(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from tai42_skeleton.app.epoch import build_and_discard_epoch

    app_state = install_boot("boot-app")
    boot_epoch = current_epoch()
    env_before = dict(os.environ)

    async def _rebuild(_epoch: Epoch, _manifest: Manifest) -> None:
        raise RuntimeError("deliberate proof failure")

    with caplog.at_level("ERROR"), pytest.raises(RuntimeError, match="deliberate proof failure"):
        await build_and_discard_epoch(
            {"TAI_EPOCH_TEST_KEY": "proposed"},
            rebuild=_rebuild,
            build_serving_app=serve_sentinel("x"),
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
        )

    assert app_state["app"].name == "boot-app"
    assert current_epoch() is boot_epoch
    assert dict(os.environ) == env_before
    assert any("epoch build failed under the proposed env" in r.getMessage() for r in caplog.records)


# -- stale-settings sweep ------------------------------------------------------


async def test_a_clean_build_and_swap_cycle_leaves_no_stale_settings() -> None:
    install_boot("boot-app")

    # The retire resets the settings and then sweeps the retired generation; a clean
    # cycle (no holder pins a retired-epoch settings instance) reports zero.
    retired_number = current_epoch().number
    await build_and_swap_epoch(
        {"K": "v"},
        rebuild=no_rebuild,
        build_serving_app=serve_sentinel("new-app"),
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )
    assert sweep_stale_settings(retired_number) == []


async def _install_boot_generation(rebuild: Callable[[Epoch, Manifest], Awaitable[None]]) -> None:
    """Install a boot epoch whose core the given ``rebuild`` seam builds, holding no local reference to it."""
    boot = Epoch(number=current_client_epoch(), serving_app=SentinelServingApp("boot"))
    await rebuild(boot, empty_manifest())
    epoch_mod._current = boot


async def _serving_core_rebuild(epoch: Epoch, _manifest: Manifest) -> None:
    """The default rebuild's serving-core step plus the identity provider a build instantiates per generation.

    The core carries the access-control adapter chain read under the applied env, and the
    redis identity provider is built against the same settings the way the build's
    provider probe does, so both settings families the generation reads are held by it.
    """
    from tai42_identity_redis.redis_api_key_provider import RedisApiKeyProvider

    from tai42_skeleton.access_control.settings import access_control_settings
    from tai42_skeleton.app import instance

    core = instance.app._build_serving_core()
    core.active_auth_providers["redis"] = RedisApiKeyProvider(access_control_settings())
    epoch.core = core


async def _record_built_core(epoch: Epoch) -> SentinelServingApp:
    """The default build's serving step: a serving surface that reaches the epoch's core.

    The returned serving surface reaches the core, as a real one reaches its FastMCP.
    """
    return SentinelServingApp("new-app", core=epoch.core)


_KEPT_GENERATIONS: list[object] = []


@pytest.fixture
def _access_control_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control and the redis identity provider on."""
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "true")
    monkeypatch.setenv("TAI_IDENTITY_REDIS_URL", "redis://127.0.0.1:1/0")
    reset_all_settings()
    # The process app holds its own scaffold core's settings for the process life;
    # move past the epoch it was read under so only this test's generations are swept.
    advance_client_epoch()


@pytest.mark.usefixtures("_access_control_on")
async def test_reloads_with_access_control_on_report_no_stale_settings(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    await _install_boot_generation(_serving_core_rebuild)
    with caplog.at_level(logging.ERROR, logger="tai42_kit.settings.cache_registry"):
        for _ in range(3):
            await build_and_swap_epoch(
                {"ACCESS_CONTROL_ENABLE": "true", "TAI_IDENTITY_REDIS_URL": "redis://127.0.0.1:1/0"},
                rebuild=_serving_core_rebuild,
                build_serving_app=_record_built_core,
                drain_deadline=0.1,
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
            )
    # Each generation's settings carry its own epoch, so the live generation's adapter chain
    # and identity provider are never reported as holders of the generation it replaced.
    assert "Stale settings instance" not in caplog.text


_ACCESS_CONTROL_ENV = {"ACCESS_CONTROL_ENABLE": "true", "TAI_IDENTITY_REDIS_URL": "redis://127.0.0.1:1/0"}


async def _reload_access_control_generation() -> None:
    await build_and_swap_epoch(
        _ACCESS_CONTROL_ENV,
        rebuild=_serving_core_rebuild,
        build_serving_app=_record_built_core,
        drain_deadline=0.1,
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )


class _RequestLike:
    """A served request as the runtime keeps it: its scope points at the generation's serving surface."""

    def __init__(self, app: object) -> None:
        self.scope = {"app": app}


# The request a context snapshot carries, as a web framework's request variable does.
_held_request: ContextVar[_RequestLike | None] = ContextVar("test_held_request", default=None)


def _context_holding_a_request_to(surface: object) -> contextvars.Context:
    """A context snapshot of a request the given surface served, the hold a runtime timer or task keeps."""
    context = contextvars.Context()
    context.run(_held_request.set, _RequestLike(surface))
    return context


def _stale_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "Stale settings instance" in r.getMessage()]


def _pending(number: int) -> list[retired_mod.RetiredGeneration]:
    return [generation for generation in retired_mod.retired_generations() if generation.number == number]


@pytest.mark.usefixtures("_access_control_on")
async def test_a_retired_generation_still_reachable_from_a_request_context_is_not_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import asyncio
    import gc
    import logging

    await _install_boot_generation(_serving_core_rebuild)
    with caplog.at_level(logging.ERROR, logger="tai42_kit.settings.cache_registry"):
        await _reload_access_control_generation()
        served = current_epoch()
        retired = served.number
        held_context = _context_holding_a_request_to(served.serving_app)
        del served
        await _reload_access_control_generation()
        await asyncio.sleep(0)
        # A request the retired generation served is still kept by the runtime: the
        # generation is legitimately reachable and nothing is reported yet.
        assert _stale_lines(caplog) == []
        assert [generation.surface_alive for generation in _pending(retired)] == [True]
        del held_context
        gc.collect()
        await asyncio.sleep(0)
    # Once its serving surface is collected the generation is certified, and nothing of it remains.
    assert _pending(retired) == []
    assert _stale_lines(caplog) == []


_CAPTURED: list[object] = []


@pytest.mark.usefixtures("_access_control_on")
async def test_a_captured_settings_singleton_is_reported_when_its_generation_is_collected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import asyncio
    import gc
    import logging

    await _install_boot_generation(_serving_core_rebuild)
    try:
        with caplog.at_level(logging.ERROR, logger="tai42_kit.settings.cache_registry"):
            await _reload_access_control_generation()
            served = current_epoch()
            retired = served.number
            assert served.core is not None
            _CAPTURED.append(served.core._fast_mcp.auth)  # a module global keeps the generation's adapter
            held_context = _context_holding_a_request_to(served.serving_app)
            del served
            await _reload_access_control_generation()
            await asyncio.sleep(0)
            assert _stale_lines(caplog) == []  # judged only once the generation is released
            del held_context
            gc.collect()
            await asyncio.sleep(0)
        lines = _stale_lines(caplog)
        assert len(lines) == 1, lines
        assert f"AccessControlSettings (epoch {retired})" in lines[0]
        assert "AuthAdapter" in lines[0]
    finally:
        _CAPTURED.clear()


@pytest.mark.usefixtures("_access_control_on")
async def test_a_reload_still_reports_a_retired_generation_something_keeps(caplog: pytest.LogCaptureFixture) -> None:
    import asyncio
    import gc
    import logging

    await _install_boot_generation(_serving_core_rebuild)
    try:
        with caplog.at_level(logging.ERROR, logger="tai42_kit.settings.cache_registry"):
            await _reload_access_control_generation()
            _KEPT_GENERATIONS.append(current_epoch().core)  # the whole core outlives its surface
            await _reload_access_control_generation()
            gc.collect()
            await asyncio.sleep(0)
    finally:
        _KEPT_GENERATIONS.clear()
    stale_lines = _stale_lines(caplog)
    assert any("AccessControlSettings" in line and "AuthAdapter" in line for line in stale_lines), stale_lines
    assert any("RedisIdentitySettings" in line and "RedisApiKeyProvider" in line for line in stale_lines), stale_lines


async def test_a_surface_collected_on_another_thread_is_certified_on_the_serving_loop() -> None:
    import asyncio
    import threading

    install_boot("boot-app")
    held: list[object] = []
    build_new_app = serve_sentinel("new-app")

    await build_and_swap_epoch(
        {},
        rebuild=no_rebuild,
        build_serving_app=build_new_app,
        drain_deadline=0.1,
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )
    retired = current_epoch().number
    held.append(current_epoch().serving_app)
    await build_and_swap_epoch(
        {},
        rebuild=no_rebuild,
        build_serving_app=build_new_app,
        drain_deadline=0.1,
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )
    assert [generation.surface_alive for generation in _pending(retired)] == [True]

    collector = threading.Thread(target=held.clear)
    collector.start()
    poll_until_blocking(lambda: not collector.is_alive())
    assert [generation.surface_alive for generation in _pending(retired)] == [False]
    await asyncio.sleep(0)
    assert _pending(retired) == []


def test_no_certification_is_scheduled_on_a_closed_loop() -> None:
    import asyncio

    loop = asyncio.new_event_loop()
    loop.close()
    retired_mod._schedule_certification(loop, 0)  # the process stopped serving: nothing to schedule


async def test_clear_epoch_disarms_the_pending_certifications() -> None:
    install_boot("boot-app")
    await build_and_swap_epoch(
        {},
        rebuild=no_rebuild,
        build_serving_app=serve_sentinel("served-app"),
        drain_deadline=0.1,
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )
    surface = current_epoch().serving_app
    retired = current_epoch().number
    await build_and_swap_epoch(
        {},
        rebuild=no_rebuild,
        build_serving_app=serve_sentinel("new-app"),
        drain_deadline=0.1,
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )
    assert [generation.number for generation in retired_mod.retired_generations()] == [retired]

    await epoch_mod.clear_epoch()
    assert retired_mod.retired_generations() == ()
    del surface  # collected after the process left its generations: nothing is scheduled


class _RequestScopedSettings(BaseSettings):
    value: int = 1


@settings_cache
def _request_scoped_settings() -> _RequestScopedSettings:
    return _RequestScopedSettings()


async def _door_reload_with_a_concurrent_request(
    release_within_budget: bool, caplog: pytest.LogCaptureFixture
) -> list[str]:
    """A door-driven reload while a concurrent request holds a settings instance across an await.

    The driving request and the concurrent one are both admitted on the retiring
    generation; the concurrent one read its settings before the reload and finishes
    on the old generation (within the drain budget, or past it). The driver answers
    after the concurrent request's drain is decided. Returns the order of the driver's
    answer and the transport close.
    """
    install_boot("boot-app")
    await build_and_swap_epoch(
        {},
        rebuild=no_rebuild,
        build_serving_app=serve_sentinel("served-app"),
        drain_deadline=0.1,
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )
    boot = current_epoch()
    order: list[str] = []
    boot.supervisor = ClosingSupervisor(order)  # type: ignore[assignment]
    boot.admit()  # the concurrent request
    answered = asyncio.get_running_loop().create_future()
    swapped = asyncio.Event()
    driver_answers = asyncio.Event()

    async def _concurrent_request() -> None:
        # The request runs inside the generation's serving surface and reads its settings.
        scope = {"app": boot.serving_app}
        settings = _request_scoped_settings()
        await answered
        assert settings.value == 1
        assert scope["app"] is not None
        boot.release()

    async def _driver() -> None:
        async with reload_gate.driving():
            await build_and_swap_epoch(
                {"TAI_EPOCH_DOOR_RELOAD": "v"},
                rebuild=no_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                drain_deadline=0.5,
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
            )
        swapped.set()
        await park_until(driver_answers)
        order.append("driver answered")

    request = asyncio.create_task(_concurrent_request())
    await asyncio.sleep(0)
    driver = served_request(boot, _driver)
    try:
        await wait_reached(swapped, "the driven swap")
    finally:
        os.environ.pop("TAI_EPOCH_DOOR_RELOAD", None)
    if release_within_budget:
        answered.set_result(None)
        await request
    else:
        # The concurrent request outlives the budget: wait until the tail has reported it.
        await poll_until(lambda: DRAIN_ERROR in caplog.text)
    driver_answers.set()
    await driver
    await deferred_tails_finished()
    if not release_within_budget:
        answered.set_result(None)
        await request
    del request, driver
    await asyncio.sleep(0)
    return order


async def test_a_door_driven_reload_sweeps_after_the_in_flight_requests_finish(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    with caplog.at_level(logging.ERROR):
        order = await _door_reload_with_a_concurrent_request(release_within_budget=True, caplog=caplog)
    # The request finished on the old generation inside the drain budget, before the sweep.
    assert "Stale settings instance" not in caplog.text
    assert DRAIN_ERROR not in caplog.text
    assert order == ["driver answered", "closed"]


async def test_a_door_driven_reload_reports_a_request_past_the_drain_budget_and_no_settings_it_releases(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    with caplog.at_level(logging.ERROR):
        order = await _door_reload_with_a_concurrent_request(release_within_budget=False, caplog=caplog)
    # The drain reports the concurrent request it could not wait for — never the driver, which
    # it does not count — and the close waits for the driver's answer. The request releases its
    # settings when it ends, so nothing is reported while it runs on the retired generation or
    # once that generation is certified.
    assert f"1 unit(s) of work {DRAIN_ERROR}" in caplog.text
    assert order == ["driver answered", "closed"]
    assert "Stale settings instance" not in caplog.text


_request_context_state: ContextVar[object | None] = ContextVar("test_request_context_state", default=None)


async def test_a_door_driven_reload_starts_the_new_generations_tasks_outside_the_driving_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The driving request's context reaches the retiring generation; nothing the new one keeps copies it."""
    import asyncio
    import logging

    install_boot("boot-app")
    boot = current_epoch()
    retired_number = boot.number
    # The surface every request of the generation points at: it stays reachable while the
    # driving request (its task and context) lives, so the generation is judged after it.
    surface = SentinelServingApp("boot-surface")
    boot.record_serving_surface(surface)
    generation_tasks: list[asyncio.Task[bool]] = []

    def _spawn_generation_task() -> None:
        generation_tasks.append(asyncio.get_running_loop().create_task(asyncio.Event().wait()))

    async def _build(_epoch: Epoch) -> SentinelServingApp:
        _spawn_generation_task()  # the generation's lifespan supervisor
        return SentinelServingApp("new-app")

    async def _establish() -> None:
        _spawn_generation_task()  # a periodic loop of the generation

    async def _driving_request() -> None:
        # The request carries an object of the retiring generation in its context.
        _request_context_state.set(_request_scoped_settings())
        try:
            async with reload_gate.driving():
                await build_and_swap_epoch(
                    {"TAI_EPOCH_DOOR_RELOAD": "v"},
                    rebuild=no_rebuild,
                    build_serving_app=_build,
                    run_post_swap_handlers=_establish,
                    drain_deadline=1.0,
                    ownership=DeploymentOwnership(),
                    read_manifest=empty_manifest,
                )
        finally:
            os.environ.pop("TAI_EPOCH_DOOR_RELOAD", None)

    try:
        with caplog.at_level(logging.ERROR, logger="tai42_kit.settings.cache_registry"):
            driver = served_request(boot, _driving_request, context=contextvars.Context(), surface=surface)
            await driver
            await deferred_tails_finished()
            del driver, surface
            gc.collect()
            async with asyncio.timeout(WAIT_TIMEOUT_S):
                while any(generation.number == retired_number for generation in retired_mod.retired_generations()):
                    await asyncio.sleep(0)
        assert len(generation_tasks) == 2
        assert all(_request_context_state not in task.get_context() for task in generation_tasks)
        assert "Stale settings instance" not in caplog.text
    finally:
        for task in generation_tasks:
            task.cancel()
        await asyncio.gather(*generation_tasks, return_exceptions=True)


_rebuild_driver: ContextVar[str | None] = ContextVar("test_rebuild_driver", default=None)


async def test_the_rebuild_runs_on_the_serving_loop_as_the_reimports_own_work_outside_the_driving_request() -> None:
    """The rebuild is a coroutine the build awaits on the loop that drives it, in a task that
    starts from no request's context and belongs to the re-import holding the fork gate."""
    install_boot("boot-app")
    seen: dict[str, object] = {}

    async def _rebuild(_epoch: Epoch, _manifest: Manifest) -> None:
        seen["loop"] = asyncio.get_running_loop()
        seen["driver"] = _rebuild_driver.get()
        with fork_gate._cond:
            seen["own_work"] = fork_gate._runs_own_work()

    token = _rebuild_driver.set("driving-request")
    try:
        async with fork_gate.exclusive_async(timeout=WAIT_TIMEOUT_S):
            await build_and_swap_epoch(
                {"TAI_EPOCH_REBUILD_LOOP": "v"},
                rebuild=_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                drain_deadline=0.1,
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
            )
    finally:
        _rebuild_driver.reset(token)
        os.environ.pop("TAI_EPOCH_REBUILD_LOOP", None)

    assert seen == {"loop": asyncio.get_running_loop(), "driver": None, "own_work": True}


def test_the_sweep_flags_a_leaked_retired_settings_instance() -> None:
    from pydantic_settings import BaseSettings

    class _Leaky(BaseSettings):
        pass

    # Stamp an instance under the current epoch, then advance so it is retired.
    leaked = _Leaky()
    _stamp_settings(leaked)
    retired = current_client_epoch()
    advance_client_epoch()
    # A still-reachable retired-epoch instance is reported (never dropped).
    stale = sweep_stale_settings(retired)
    assert any(h.settings_type.endswith("_Leaky") for h in stale)


# -- unified per-epoch handler list --------------------------------------------


def test_epoch_handlers_dedup_and_preserve_order() -> None:
    def schema_gate() -> None: ...
    def seed_roles() -> None: ...
    def rehydrate_presets() -> None: ...
    def rehydrate_sub_mcp() -> None: ...
    def reset_reserved_paths() -> None: ...

    class _App:
        def __init__(self) -> None:
            # Presets registered before sub-MCP on startup (the order that must
            # hold), both also on reload; reset_reserved_paths is reload-only.
            self._startup_handlers = {
                "schema_gate": schema_gate,
                "seed_roles": seed_roles,
                "rehydrate_presets": rehydrate_presets,
                "rehydrate_sub_mcp": rehydrate_sub_mcp,
            }
            self._reload_handlers = {
                "reset_reserved_paths": reset_reserved_paths,
                "rehydrate_presets": rehydrate_presets,
                "rehydrate_sub_mcp": rehydrate_sub_mcp,
            }

    handlers = TaiMCPLifecycleMixin._epoch_handlers(_App())  # type: ignore[arg-type]

    # Each handler once, startup order preserved (presets before sub-MCP), the
    # reload-only handler appended after.
    assert handlers == [schema_gate, seed_roles, rehydrate_presets, rehydrate_sub_mcp, reset_reserved_paths]


# -- accessors -----------------------------------------------------------------


def test_current_epoch_raises_before_boot() -> None:
    assert current_epoch_or_none() is None
    with pytest.raises(RuntimeError, match="no serving epoch is installed"):
        current_epoch()


async def test_is_epoch_rebuild_in_progress_true_only_during_a_build() -> None:
    """The MCP viability probe reads this to pick the SHORT reload budget during a rebuild and
    the generous cold-boot one otherwise: it is True only while ``build_and_swap_epoch`` is
    populating the new generation, and False at steady serve (and after the swap)."""
    install_boot("boot-app")
    assert epoch_mod.is_epoch_rebuild_in_progress() is False  # steady serve, no build

    seen: list[bool] = []

    async def _rebuild(_epoch: Epoch, _manifest: Manifest) -> None:
        seen.append(epoch_mod.is_epoch_rebuild_in_progress())

    await build_and_swap_epoch(
        {"K": "v"},
        rebuild=_rebuild,
        build_serving_app=serve_sentinel("new-app"),
        ownership=DeploymentOwnership(),
        read_manifest=empty_manifest,
    )
    assert seen == [True]  # True while the build populated the new generation
    assert epoch_mod.is_epoch_rebuild_in_progress() is False  # cleared once the swap completed


def test_settings_cache_is_used_by_the_sweep_roster() -> None:
    # A sanity anchor that the sweep roster the epoch retire depends on is populated
    # by the standard cached-accessor path.
    calls: list[int] = []

    @settings_cache
    def _accessor():
        calls.append(1)
        from pydantic_settings import BaseSettings

        return BaseSettings()

    _accessor()
    assert calls == [1]
