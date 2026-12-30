"""A holder whose hold has ended acts on no compute: the compute's doors and the engine's shutdown refuse first,
and a hold ended on a failure drops the exec handle at its end. The compute's create carries the record's
limits."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.sandbox import PreparedEnvironmentRef, SandboxSessionSpec
from tai42_kit.sessions.live_cache import drop_handle, keep_handle, live_handle
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.sessions.actor import compute
from tai42_skeleton.sessions.actor.compute import (
    bring_compute_up,
    drop_exec_handle,
    end_compute,
    running_handle,
    sleep_compute,
)
from tai42_skeleton.sessions.actor.engine import shutdown_engine
from tai42_skeleton.sessions.actor.held import HeldSession, Hold, HoldEndedError
from tai42_skeleton.sessions.actor.holder import Holder

from .conftest import ended_hold, held_session, holding_until


class _RecordingKind:
    """A kind whose shutdown records that it was called."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def shutdown(self, rt: Any) -> Any:
        self.calls.append("shutdown")
        return SimpleNamespace(failure=None)


def _held_on_its_compute(hold: Hold, kind: Any = None) -> HeldSession:
    """A held view whose record and runtime session name the compute ``sbx-1``."""
    return held_session(
        hold, kind=kind, record=SimpleNamespace(sandbox_session_id="sbx-1"), sandbox=SimpleNamespace(id="sbx-1")
    )


@pytest.fixture
def provider_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every reach for the provider; a test that refuses first sees none."""
    calls: list[str] = []

    class _Sandboxes:
        def require_sandbox(self) -> Any:
            calls.append("require_sandbox")
            raise AssertionError("an act on the compute reached the provider")

    monkeypatch.setattr(compute, "tai42_app", SimpleNamespace(sandboxes=_Sandboxes()))
    return calls


class _CreatingSandbox:
    """A provider that prepares any environment and records each spec it creates a session from."""

    def __init__(self) -> None:
        self.specs: list[SandboxSessionSpec] = []

    async def prepare_environment(self, environment: Any) -> PreparedEnvironmentRef:
        return PreparedEnvironmentRef(cache_key="sha256:ab")

    async def create_session(self, spec: SandboxSessionSpec) -> Any:
        self.specs.append(spec)
        return SimpleNamespace(id="sbx-1")


@pytest.mark.parametrize(
    "limits",
    [
        {"network": "none", "cpu": None, "memory_mb": None, "disk_class": None},
        {"network": "internal", "cpu": 0.5, "memory_mb": 512, "disk_class": "fast-block"},
    ],
)
async def test_the_compute_s_create_carries_the_record_s_limits(
    limits: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _CreatingSandbox()
    monkeypatch.setattr(
        compute, "tai42_app", SimpleNamespace(sandboxes=SimpleNamespace(require_sandbox=lambda: sandbox))
    )
    monkeypatch.setattr(compute, "read_engine_hosts", lambda kind: [])

    async def no_way_hosts(kind: Any, owner: str) -> list[str]:
        return []

    monkeypatch.setattr(compute, "session_way_hosts", no_way_hosts)
    kind = SimpleNamespace(environment=lambda template: SimpleNamespace(home_path="/home/agent"))
    record = SimpleNamespace(owner="user:alice", **limits)
    held = held_session(Hold("t-1"), kind=kind, record=record)
    try:
        assert await bring_compute_up(held, failure_code="open_failed") == "sbx-1"
    finally:
        drop_handle("s-1")
    (spec,) = sandbox.specs
    assert spec.model_dump(include=set(limits)) == limits
    assert spec.ttl_seconds is None


async def _brought_up(held: HeldSession) -> None:
    await bring_compute_up(held, failure_code="wake_failed")


async def _slept(held: HeldSession) -> None:
    await sleep_compute(held)


async def _ended(held: HeldSession) -> None:
    await end_compute(held, remove_disks=False)


async def _handle_read(held: HeldSession) -> None:
    await running_handle(held)


@pytest.mark.parametrize("act", [_handle_read, _brought_up, _slept, _ended])
async def test_a_compute_act_on_a_hold_that_ended_is_refused_before_any_provider_call(
    act: Callable[[HeldSession], Awaitable[None]], provider_calls: list[str]
) -> None:
    held = _held_on_its_compute(ended_hold())
    with pytest.raises(HoldEndedError, match=r"^the hold on session s-1 has ended$"):
        await act(held)
    assert provider_calls == []


async def test_an_engine_shutdown_on_a_hold_that_ended_is_refused_before_the_kind_is_called() -> None:
    kind = _RecordingKind()
    held = _held_on_its_compute(ended_hold(), kind)
    held.engine_up = True
    with pytest.raises(HoldEndedError):
        await shutdown_engine(held, cast(Any, None))
    assert kind.calls == []
    assert held.engine_up is True


async def test_an_engine_shutdown_on_a_live_hold_calls_the_kind() -> None:
    kind = _RecordingKind()
    held = _held_on_its_compute(Hold("t-1"), kind)
    held.engine_up = True
    assert await shutdown_engine(held, cast(Any, None)) is None
    assert kind.calls == ["shutdown"]
    assert held.engine_up is False


async def _running(sandbox_session_id: str) -> str | None:
    return "running"


async def test_dropping_the_exec_handle_empties_the_holder_s_handle_and_the_live_cache() -> None:
    held = _held_on_its_compute(Hold("t-1"))
    keep_handle("s-1", cast(Any, held.sandbox))
    try:
        drop_exec_handle(held)
        assert held.sandbox is None
        assert await live_handle("s-1", "sbx-1", _running) is None
    finally:
        drop_handle("s-1")


async def test_a_hold_ended_on_a_failure_drops_the_exec_handle_once_its_holder_s_run_has_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = _held_on_its_compute(Hold("t-1"))
    keep_handle("s-1", cast(Any, held.sandbox))
    try:
        ends = asyncio.Event()
        holding = asyncio.create_task(holding_until(monkeypatch, Holder(held, continued=True), ends).run())

        async def lease_kept() -> bool:
            return False

        monkeypatch.setattr(held, "lease_is_lost", lease_kept)
        await asyncio.sleep(0)
        stopping = RuntimeError("listener down")
        held.end_hold_on(stopping)
        ends.set()
        with pytest.raises(RuntimeError) as raised:
            await asyncio.wait_for(holding, WAIT_TIMEOUT_S)
        assert raised.value is stopping
        assert held.hold.ended is True
        assert held.sandbox is None
        assert await live_handle("s-1", "sbx-1", _running) is None
    finally:
        drop_handle("s-1")
