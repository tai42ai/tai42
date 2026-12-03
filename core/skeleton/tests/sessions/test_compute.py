"""A holder whose hold has ended acts on no compute: the compute's doors and the engine's shutdown refuse first,
and the stop drops the exec handle."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_kit.sessions.live_cache import drop_handle, keep_handle, live_handle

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

from .conftest import held_session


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
    held = _held_on_its_compute(Hold("t-1", ended=True))
    with pytest.raises(HoldEndedError, match=r"^the hold on session s-1 has ended$"):
        await act(held)
    assert provider_calls == []


async def test_an_engine_shutdown_on_a_hold_that_ended_is_refused_before_the_kind_is_called() -> None:
    kind = _RecordingKind()
    held = _held_on_its_compute(Hold("t-1", ended=True), kind)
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


async def test_a_stop_drops_the_exec_handle() -> None:
    held = _held_on_its_compute(Hold("t-1"))
    keep_handle("s-1", cast(Any, held.sandbox))
    try:
        Holder(held).stop_on(RuntimeError("listener down"))
        assert held.hold.ended is True
        assert held.sandbox is None
        assert await live_handle("s-1", "sbx-1", _running) is None
    finally:
        drop_handle("s-1")
