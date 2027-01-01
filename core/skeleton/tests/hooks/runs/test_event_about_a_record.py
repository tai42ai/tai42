"""An event about an owned record fires only the hooks whose owner reads the record, decided at each attempt.

A hook whose owner does not read it ends its run as a false condition does, whatever its key or its enabled state:
nothing is bound, runs, renders, is logged or noticed.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Collection, Sequence
from typing import Any

import pytest
from tai42_contract.ownership import OwnedRecord
from tai42_contract.template import TemplatedText
from tai42_kit.ownership import whole_store_registration

from tai42_skeleton.app import instance
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.hooks.runs import runtime
from tai42_skeleton.hooks.runs import spawn as spawn_module
from tai42_skeleton.hooks.runs.models import DispatchKey, OwnedRecordName
from tai42_skeleton.hooks.runs.sweep import sweep_tick
from tai42_skeleton.ownership import check

from ..._fakes.access_control_gate import set_execution_gate
from ..._fakes.caller_identity import gate_on_with_built_keys
from ..._fakes.ownership_check import every_role_reads_every_feature
from ..._fakes.team_kinds import WIDGETS, Widget
from .conftest import ToolCall, all_runs, as_process, held_run, hook

_W1 = OwnedRecordName("widgets", "w1")


class Widgets:
    """The widget kind's records by name, every name asked of them, and the fault a read raises while one is set."""

    def __init__(self) -> None:
        self.records: dict[str, OwnedRecord] = {"w1": Widget(owner="alice")}
        self.asked: list[tuple[str, ...]] = []
        self.fault: Exception | None = None

    @classmethod
    def installed(cls, monkeypatch: pytest.MonkeyPatch) -> Widgets:
        """The kind registered on a fresh process app, its records served from the answer."""
        widgets = cls()

        async def read_all() -> Sequence[tuple[str, OwnedRecord]]:
            return list(widgets.records.items())

        async def rewrite(name: str, _as_read: OwnedRecord, new: OwnedRecord) -> None:
            widgets.records[name] = new

        registration = whole_store_registration(WIDGETS, read_all=read_all, rewrite=rewrite)
        records_named = registration.records_named

        async def recorded(names: Collection[str]) -> Sequence[tuple[str, OwnedRecord]]:
            widgets.asked.append(tuple(names))
            if widgets.fault is not None:
                raise widgets.fault
            return await records_named(names)

        app = TaiMCP(name="widgets")
        app.ownership.register(dataclasses.replace(registration, records_named=recorded))
        monkeypatch.setattr(instance, "_app", app)
        return widgets

    def share(self, shared_with: Any, *, enabled: bool = True) -> None:
        self.records["w1"] = Widget(owner="alice", visibility="shared", shared_with=shared_with, enabled=enabled)


@pytest.fixture
def widgets(monkeypatch: pytest.MonkeyPatch) -> Widgets:
    """The widgets with access control on, each key ``k-<name>`` its principal's, every role reading every feature."""
    gate_on_with_built_keys(monkeypatch, lambda key: key.removeprefix("k-"))
    every_role_reads_every_feature(monkeypatch)
    return Widgets.installed(monkeypatch)


def _hook_of(principal: str, **fields: Any):
    return hook(principal, runs_as=f"k-{principal}", owner=principal, **fields)


async def _fire(manager, hook_runs, about: OwnedRecordName | None = _W1) -> str:
    [run_id] = (await manager.on_event("t", {"n": 1}, about=about)).run_ids
    await hook_runs.drain()
    return run_id


async def _fires(manager, hook_runs, world) -> bool:
    """Whether the topic's one hook runs its tool on an event about the widget; its run is gone either way."""
    before = len(world.tools.calls)
    await _fire(manager, hook_runs)
    assert await all_runs(manager) == []
    return len(world.tools.calls) > before


async def test_the_owners_hook_fires_on_one_read_of_the_record(backend, world, hook_runs, clock, widgets) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of("alice"))

    assert await _fires(manager, hook_runs, world)

    assert [call.user_id for call in world.tools.calls] == ["k-alice"]
    assert widgets.asked == [("w1",)]


@pytest.mark.parametrize("condition", ['error("never")', ".n == 1"])
async def test_the_hook_of_an_owner_who_does_not_read_the_record_ends_before_its_condition(
    condition, backend, world, hook_runs, clock, widgets, notices, caplog
) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of("bob", condition=TemplatedText(content=condition)))
    caplog.set_level(logging.WARNING)

    assert not await _fires(manager, hook_runs, world)

    assert notices == []
    assert caplog.records == []


async def test_a_sharees_hook_fires_while_its_role_reads_the_kinds_feature(
    backend, world, hook_runs, clock, widgets, monkeypatch
) -> None:
    widgets.share(["bob"])
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of("bob"))

    assert await _fires(manager, hook_runs, world)

    async def reads_nothing(_principal: str, _tags: Collection[str]) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(check, "principal_readable_feature_tags", reads_nothing)
    assert not await _fires(manager, hook_runs, world)


async def test_a_sharee_s_hook_fires_by_its_owner_s_role_not_its_key_s(
    backend, world, hook_runs, clock, widgets, monkeypatch
) -> None:
    async def the_key_reads_nothing(_tags: Collection[str]) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(check, "readable_feature_tags", the_key_reads_nothing)
    widgets.share(["bob"])
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of("bob"))

    assert await _fires(manager, hook_runs, world)
    assert [call.user_id for call in world.tools.calls] == ["k-bob"]


async def _ends_quietly(manager, hook_runs, world, notices, caplog) -> None:
    """Fire the topic's one hook and assert its run ends with nothing run, kept, noticed or logged."""
    caplog.set_level(logging.WARNING)
    assert not await _fires(manager, hook_runs, world)
    assert notices == []
    assert caplog.records == []


async def test_a_hook_whose_key_does_not_bind_ends_quietly_on_a_record_its_owner_does_not_read(
    backend, world, hook_runs, clock, widgets, notices, caplog
) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(hook("bob", runs_as="k-nobody", owner="bob"))

    await _ends_quietly(manager, hook_runs, world, notices, caplog)


async def test_a_disabled_hook_ends_quietly_on_a_record_its_owner_does_not_read(
    backend, world, hook_runs, clock, widgets, notices, caplog
) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of("bob", enabled=False))

    await _ends_quietly(manager, hook_runs, world, notices, caplog)


async def test_a_hook_whose_target_does_not_resolve_ends_quietly_on_a_record_its_owner_does_not_read(
    backend, world, hook_runs, clock, widgets, notices, caplog, monkeypatch
) -> None:
    async def unresolved(_key: str) -> None:
        raise ConnectionError("the target's connector is down")

    monkeypatch.setattr(instance.app._tool_binding, "resolve_door_target", unresolved)
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of("bob", tool_kwargs={"n": 1}))

    await _ends_quietly(manager, hook_runs, world, notices, caplog)


async def test_a_disabled_hook_on_a_record_its_owner_reads_is_held_failed(
    backend, world, hook_runs, clock, widgets, notices
) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of("alice", enabled=False))

    run = await held_run(manager, await _fire(manager, hook_runs))

    assert run.status == "failed"
    assert "is disabled" in (run.last_error or "")
    assert world.tools.calls == []
    assert len(notices) == 1


@pytest.mark.parametrize(("principal", "fires"), [("alice", True), ("bob", False)])
async def test_a_disabled_record_is_read_by_its_owner_alone(
    principal, fires, backend, world, hook_runs, clock, widgets
) -> None:
    widgets.share("*", enabled=False)
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of(principal))

    assert await _fires(manager, hook_runs, world) is fires


async def test_a_record_that_is_gone_fires_no_hook(backend, world, hook_runs, clock, widgets, notices, caplog) -> None:
    del widgets.records["w1"]
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of("alice"))
    caplog.set_level(logging.WARNING)

    assert not await _fires(manager, hook_runs, world)

    assert notices == []
    assert caplog.records == []


async def test_a_record_shared_later_fires_the_hook_from_the_next_event(
    backend, world, hook_runs, clock, widgets
) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of("bob"))

    assert not await _fires(manager, hook_runs, world)
    widgets.share(["bob"])
    assert await _fires(manager, hook_runs, world)


async def test_with_access_control_off_every_hook_reads_the_record(
    backend, world, hook_runs, clock, widgets, monkeypatch
) -> None:
    set_execution_gate(monkeypatch, enable=False)
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of("bob"))

    assert await _fires(manager, hook_runs, world)


async def test_an_event_about_no_record_fires_without_a_record_read(backend, world, hook_runs, clock, widgets) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of("bob"))

    await _fire(manager, hook_runs, about=None)

    assert len(world.tools.calls) == 1
    assert widgets.asked == []


async def test_a_fault_of_the_record_read_is_retried_until_the_hook_fires(
    backend, world, hook_runs, clock, widgets
) -> None:
    widgets.fault = ConnectionError("store down")
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of("alice"))
    base = manager.settings.run_retry_base_seconds

    run = await held_run(manager, await _fire(manager, hook_runs))

    assert (run.status, run.attempts, run.acted, run.last_error_kind) == ("pending", 1, "", "unavailable")
    assert run.next_attempt_at == clock.t + base
    assert world.tools.calls == []

    widgets.fault = None
    clock.advance(base)
    await sweep_tick()
    await hook_runs.drain()

    assert await all_runs(manager) == []
    assert len(world.tools.calls) == 1


async def test_a_kind_nothing_registers_is_retried_then_held_failed(
    backend, world, hook_runs, clock, widgets, notices
) -> None:
    manager = hook_runs.use(backend.manager(run_max_attempts=2))
    await manager.register(_hook_of("alice"))

    run_id = await _fire(manager, hook_runs, about=OwnedRecordName("gizmos", "g1"))
    assert (await held_run(manager, run_id)).status == "pending"
    clock.advance(manager.settings.run_retry_cap_seconds)
    await sweep_tick()
    await hook_runs.drain()

    run = await held_run(manager, run_id)
    assert (run.status, run.attempts, run.acted) == ("failed", 2, "")
    assert run.last_error is not None
    assert "unknown owned kind 'gizmos'" in run.last_error
    assert world.tools.calls == []
    assert len(notices) == 1


@pytest.mark.parametrize(("principal", "calls"), [("alice", 1), ("bob", 0)])
async def test_a_reclaimed_run_still_names_its_record_and_its_attempt_makes_the_check(
    principal, calls, backend, world, hook_runs, clock, widgets, monkeypatch
) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of(principal))
    spawn = spawn_module.spawn_attempt
    as_process(monkeypatch, "dead-host:1:aaaa")
    monkeypatch.setattr(spawn_module, "spawn_attempt", lambda job: None)
    [run_id] = (await manager.on_event("t", {"n": 1}, about=_W1)).run_ids
    assert (await held_run(manager, run_id)).about == _W1

    hook_runs.use(backend.peer(manager))
    as_process(monkeypatch, "live-host:2:bbbb")
    monkeypatch.setattr(spawn_module, "spawn_attempt", spawn)
    clock.advance(manager.settings.run_lease_seconds + 1)
    await sweep_tick()
    await hook_runs.drain()

    assert widgets.asked == [("w1",)]
    assert len(world.tools.calls) == calls
    assert await all_runs(manager) == []


@pytest.mark.parametrize(
    ("principal", "key", "calls"), [("alice", "k-alice", 1), ("bob", "k-bob", 0), ("bob", "k-nobody", 0)]
)
async def test_a_replayed_start_makes_the_reader_check(
    principal, key, calls, backend, world, hook_runs, clock, widgets, notices, caplog
) -> None:
    async def down(_call: ToolCall) -> None:
        raise RuntimeError("the tool failed")

    manager = hook_runs.use(backend.manager())
    await manager.register(hook("forward", runs_as="k-alice", owner="alice"))
    world.tools.behave["probe"] = down
    run = await held_run(manager, await _fire(manager, hook_runs))
    assert (run.status, run.acted) == ("failed", "start")
    await manager.unregister("forward")
    await manager.register(hook("forward", runs_as=key, owner=principal))
    world.tools.behave.clear()
    world.tools.calls.clear()
    notices.clear()
    caplog.clear()
    caplog.set_level(logging.WARNING)

    assert (await manager.retry_hook_run(run.id, runtime.now())).outcome == "ok"
    await sweep_tick()
    await hook_runs.drain()

    assert [call.user_id for call in world.tools.calls] == [key] * calls
    assert await all_runs(manager) == []
    assert notices == []
    assert caplog.records == []


async def test_a_link_whose_key_does_not_bind_ends_quietly_on_a_record_the_hooks_owner_does_not_read(
    backend, world, hook_runs, clock, widgets, notices, caplog
) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(_hook_of("bob"))
    caplog.set_level(logging.WARNING)

    link = DispatchKey(runs_as="k-nobody", fingerprint=None, owner="nobody")
    await manager.on_event("t", {"n": 1}, about=_W1, dispatch_key=link)
    await hook_runs.drain()

    assert await all_runs(manager) == []
    assert notices == []
    assert caplog.records == []
