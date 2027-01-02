"""A writer worker running the real installer and config pipeline over in-process session advisory keys, a
sibling its fleet recycle roll restarts, and the probe of what each roll met.

The roll stands in, mid-roll, for the restarted worker's boot verification and for a second marketplace
operation on another worker and on this one."""

from __future__ import annotations

import asyncio
import importlib.metadata
from collections.abc import Mapping
from importlib import import_module
from pathlib import Path
from typing import Any, cast

import pytest
from tai42_contract.plugins import PluginSpec
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until

from tai42_skeleton.app.bus.models import FleetResult, LocalApplyResult
from tai42_skeleton.app.bus.ops import FleetOp
from tai42_skeleton.app.recycle import (
    RECYCLED,
    TIMED_OUT,
    FreshLife,
    RecycleError,
    RecycleReport,
    RecycleRow,
    RecycleStop,
)
from tai42_skeleton.db.lock_keys import MARKETPLACE_LOCK_KEY
from tai42_skeleton.marketplace import locks
from tai42_skeleton.marketplace.environments import boot_verification
from tai42_skeleton.marketplace.environments.targets import Targets
from tai42_skeleton.marketplace.environments.verify import Verification
from tai42_skeleton.marketplace.errors import OperationInProgressError
from tai42_skeleton.marketplace.installer import Installer

from .._fakes.bus import FakeBus
from .._fakes.session_advisory_keys import SessionAdvisoryKeys
from .._worker_bus import enable_bus
from ..config.fake_pipeline import FakeConfigStore, FakeReloadAdmin, _service
from ._installer_fakes import FakePip, FakeRegistry, FakeStore, no_name_held
from ._specs import make_resolved, make_spec, mcp_server_item

import_module("tai42_skeleton.backend.settings")  # declares BACKEND_MANIFEST_KEY

RECYCLE_KEY = "BACKEND_MANIFEST_KEY"


def relay_spec(version: str = "1.0.0") -> PluginSpec:
    """A descriptor-only plugin whose server reads the recycle-class key through an ``!ENV`` marker."""
    return make_spec(
        name="relay-srv",
        package=None,
        contract=None,
        version=version,
        provides=[{**mcp_server_item(), "mcp": {"command": "srv-mcp", "env": {"KEY": f"!ENV ${{{RECYCLE_KEY}}}"}}}],
    )


class _RollProbe:
    """What a restarted worker and a second operation met while each roll ran."""

    def __init__(self) -> None:
        self.rolls = 0
        self.writer_self_deferred: list[bool] = []
        self.verified_rows: list[list[tuple[str, str]]] = []
        self.verification_timed_out = False
        self.holders_during_roll: list[dict[str, list[int]]] = []
        self.other_worker_refused: list[bool] = []
        self.same_worker_refused: list[bool] = []


class _Bindings:
    """The value of the recycle-class key each worker bound, and what each worker's reload reports from it.

    A worker's reload reports the key while the stored value differs from the one it bound; a
    worker the roll restarts binds the stored value.
    """

    def __init__(self, store: FakeConfigStore) -> None:
        self._store = store
        self.bound = {"serve-writer": "OLD", "serve-b": "OLD"}

    def report(self, name: str, env: Mapping[str, str] | None = None) -> dict[str, Any]:
        """What ``name`` reports once it runs under ``env``, the stored env where none is given."""
        moved = (self._store.env if env is None else env).get(RECYCLE_KEY) != self.bound[name]
        return {"status": "ok", "env_keys": 1, "awaiting_respawn": [RECYCLE_KEY] if moved else []}

    def restarted(self, name: str) -> None:
        self.bound[name] = self._store.env.get(RECYCLE_KEY, "")


class _WriterReload(FakeReloadAdmin):
    """The writer's build of a change, reporting the key from the value the writer bound."""

    def __init__(self, bindings: _Bindings) -> None:
        super().__init__()
        self._bindings = bindings

    async def reload_from(self, env: Mapping[str, str], *args: Any, **kwargs: Any) -> dict[str, Any]:
        await super().reload_from(env, *args, **kwargs)
        return self._bindings.report("serve-writer", env)


class _ReportingBus(FakeBus):
    """The fleet bus, its sibling's reload reporting the key from the value the sibling bound."""

    def __init__(self, bindings: _Bindings) -> None:
        super().__init__(origin="serve-writer", remotes=["serve-b"])
        self._bindings = bindings
        # Set, the next broadcast raises it.
        self.fail_next: Exception | None = None

    async def publish(
        self,
        op: FleetOp,
        targets: list[str] | None,
        local: LocalApplyResult | None,
        *,
        expected_at_start: dict[str, int] | None = None,
        sent: asyncio.Future[None] | None = None,
    ) -> FleetResult:
        if self.fail_next is not None:
            error, self.fail_next = self.fail_next, None
            raise error
        self.remote_payloads["serve-b"] = self._bindings.report("serve-b")
        return await super().publish(op, targets, local, expected_at_start=expected_at_start, sent=sent)


class World:
    """One writer worker running the real installer and pipeline, a sibling the roll restarts, and the keys."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, keys: SessionAdvisoryKeys, root: Path) -> None:
        monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
        enable_bus(monkeypatch)
        self.keys = keys
        self.events: list[str] = []
        self.store = FakeStore(self.events)
        self.registry = FakeRegistry(self.events)
        self.config_store = FakeConfigStore(manifest={"mcp": []}, env={RECYCLE_KEY: "OLD"})
        self.probe = _RollProbe()
        # Set, the roll stops at serve-b with this detail instead of recycling it.
        self.roll_stops: str | None = None
        # Set, the roll waits for it before it starts.
        self.roll_gate: asyncio.Event | None = None
        self._monkeypatch = monkeypatch
        self._verification_at_boot(root)
        self.bindings = _Bindings(self.config_store)
        self.bus = _ReportingBus(self.bindings)
        service, _admin, _bus = _service(
            self.config_store, admin=_WriterReload(self.bindings), bus=self.bus, orchestrate=self.roll
        )
        self.installer = Installer(
            registry=cast("Any", self.registry),
            pip_runner=FakePip(self.events),
            store=cast("Any", self.store),
            config_service=service,
            config_manager=self.config_store,
            plugins_dir=lambda: root,
            owned_routes=list,
            reserved_prefixes=tuple,
            name_holders=no_name_held,
        )

    def _verification_at_boot(self, root: Path) -> None:
        """A freshly started process's boot verification, reading the store and recording the rows it saw."""

        def verify(plugins_dir: Path | None, rows: list[Any]) -> Verification:
            self.probe.verified_rows.append([(row.ref, row.version) for row in rows])
            return Verification(plugins_dir=plugins_dir, targets=Targets(), environments=())

        self._monkeypatch.setattr(boot_verification, "component_store_configured", lambda component: True)
        self._monkeypatch.setattr(boot_verification, "MarketplaceInstallStore", lambda: self.store)
        self._monkeypatch.setattr(boot_verification, "verify_environments", verify)
        self._monkeypatch.setattr(boot_verification, "configured_plugins_dir", lambda: root)

    async def roll(self, bus: Any, **kwargs: Any) -> RecycleReport:
        if self.roll_gate is not None:
            await park_until(self.roll_gate)
        probe = self.probe
        probe.rolls += 1
        probe.writer_self_deferred.append(kwargs["applier_self_deferred"])
        probe.holders_during_roll.append(self.keys.holders(MARKETPLACE_LOCK_KEY))
        # The worker this roll restarts boots and verifies its plugin environments.
        self._monkeypatch.setattr(boot_verification._VERIFIED, "done", False)
        try:
            await asyncio.wait_for(boot_verification.verify_environments_at_boot(), timeout=WAIT_TIMEOUT_S)
        except TimeoutError:
            probe.verification_timed_out = True
        # An operation on another worker is refused by the fleet key.
        refused = False
        try:
            async with locks.fleet_lock():
                pass
        except OperationInProgressError:
            refused = True
        probe.other_worker_refused.append(refused)
        # A second operation on this worker is refused too.
        refused = False
        try:
            await self.installer.uninstall(relay_spec().ref)
        except OperationInProgressError:
            refused = True
        probe.same_worker_refused.append(refused)
        decision = kwargs["decision"]
        if not decision.rolls_over("serve-b"):
            # The decision left the sibling running: the roll restarts nobody.
            return RecycleReport()
        # Each row carries the keys its worker reported, as the real orchestrator's rows do.
        keys = list(decision.reported["serve-b"].keys) if "serve-b" in decision.reported else []
        if self.roll_stops is not None:
            partial = RecycleReport(
                rows=[
                    RecycleRow(
                        name="serve-b",
                        kind="serve",
                        generation_before=1,
                        status=TIMED_OUT,
                        detail=self.roll_stops,
                        keys=keys,
                    )
                ],
                stopped=RecycleStop(kind="serve", name="serve-b", detail=self.roll_stops),
            )
            raise RecycleError(self.roll_stops, partial)
        self.bindings.restarted("serve-b")
        return RecycleReport(
            rows=[RecycleRow(name="serve-b", kind="serve", generation_before=1, status=RECYCLED, keys=keys)],
            fresh=[FreshLife(name="serve-b", kind="serve", generation=2)],
        )

    async def install(self, value: str) -> dict[str, Any]:
        spec = relay_spec()
        self.registry.resolved = make_resolved(spec)
        return await self.installer.install(spec.ref, env={RECYCLE_KEY: value})

    def assert_every_roll_held_the_key_shared_and_refused_a_second_operation(self) -> None:
        probe = self.probe
        assert probe.verification_timed_out is False
        for holders in probe.holders_during_roll:
            assert holders["exclusive"] == []
            assert len(holders["shared"]) == 1
        assert probe.other_worker_refused == [True] * probe.rolls
        assert probe.same_worker_refused == [True] * probe.rolls

    async def assert_a_second_operation_is_refused(self) -> None:
        with pytest.raises(OperationInProgressError, match="another marketplace operation is in progress"):
            async with locks.fleet_lock():
                pass
        with pytest.raises(OperationInProgressError, match="another marketplace operation is in progress"):
            await self.installer.uninstall(relay_spec().ref)

    def assert_the_key_is_free(self) -> None:
        assert self.keys.holders(MARKETPLACE_LOCK_KEY) == {"exclusive": [], "shared": []}
        assert locks.operation_lock.locked() is False


@pytest.fixture
def keys(monkeypatch: pytest.MonkeyPatch) -> SessionAdvisoryKeys:
    advisory = SessionAdvisoryKeys()
    monkeypatch.setattr(locks, "pinned_connection", advisory.pinned_connection)
    monkeypatch.setattr(locks, "component_store_settings", lambda component: None)
    return advisory


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, keys: SessionAdvisoryKeys, tmp_path: Path) -> World:
    return World(monkeypatch, keys, tmp_path)
