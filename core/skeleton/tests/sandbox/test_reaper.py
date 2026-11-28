"""The periodic sandbox reap loop: its three interval acts logged, and a failed act survived."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import SandboxPolicy, SandboxSessionSpec
from tai42_kit.sandbox.conformance_harness import moved_clock, overridden_settings, raising, wrapped_primitive

import tai42_skeleton.sandbox.reaper as reaper_mod
from tai42_skeleton.app.instance import build_app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.sandbox.reaper import run_sandbox_reap_loop
from tai42_skeleton.utils.tasks import cancel_and_wait

from .in_memory_provider import InMemorySandbox, ledger_on_fakeredis


class _ReapStub:
    """A stub provider whose three interval acts are scripted: the recovery, the last act of a
    tick, fires ``fired``, and ``reap`` either returns ids or raises, so the loop's log + survival
    behavior is observable."""

    def __init__(self, *, raise_error: bool, reap_interval_seconds: float = 0.01) -> None:
        self._raise = raise_error
        # A fast tick so the loop reaps promptly under test.
        self.reap_interval_seconds = reap_interval_seconds
        self.calls = 0
        self.acts: list[str] = []
        self.fired = asyncio.Event()

    async def reap(self) -> list[str]:
        self.calls += 1
        self.acts.append("reap")
        if self._raise:
            raise RuntimeError("reap boom")
        return [f"sess-{self.calls}"]

    async def remove_expired_prepared_environments(self) -> list[str]:
        self.acts.append("retention")
        return ["sha256:old"]

    async def recover_orphans(self) -> list[str]:
        self.acts.append("recovery")
        self.fired.set()
        return ["removed the creating row r1 on workspace w1 whose claim lapsed"]


@pytest.fixture
def bound_app(monkeypatch: pytest.MonkeyPatch):
    app = build_app()
    tai42_app.bind(app)
    monkeypatch.setattr(app, "_manifest", Manifest.model_validate({}), raising=False)
    return app


async def _run_until_fired(stub: _ReapStub) -> asyncio.Task[None]:
    task = asyncio.create_task(run_sandbox_reap_loop())
    try:
        await asyncio.wait_for(stub.fired.wait(), timeout=2.0)
    except TimeoutError:
        task.cancel()
        raise
    return task


async def test_reaper_reaps_and_logs_ids(bound_app, monkeypatch, caplog) -> None:
    stub = _ReapStub(raise_error=False)
    monkeypatch.setattr(bound_app._sandbox_holder, "_sandbox", stub)
    with caplog.at_level(logging.INFO, logger=reaper_mod.__name__):
        task = await _run_until_fired(stub)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert any("reaped expired session sess-1" in rec.message for rec in caplog.records)
    assert any("removed prepared environment sha256:old" in rec.message for rec in caplog.records)
    assert any("recovery act: removed the creating row r1" in rec.message for rec in caplog.records)
    assert stub.acts[:3] == ["reap", "retention", "recovery"]


async def test_reaper_logs_exception_loudly_and_continues(bound_app, monkeypatch, caplog) -> None:
    stub = _ReapStub(raise_error=True)
    monkeypatch.setattr(bound_app._sandbox_holder, "_sandbox", stub)
    with caplog.at_level(logging.ERROR, logger=reaper_mod.__name__):
        task = await _run_until_fired(stub)
        # The loop must survive the failed act — still running, never dead, its other acts run.
        await asyncio.sleep(0.05)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert any(rec.levelno == logging.ERROR and "the reap act failed" in rec.message for rec in caplog.records)
    assert stub.calls >= 2  # it kept ticking after the first failure
    assert "retention" in stub.acts
    assert "recovery" in stub.acts


async def test_reaper_ticks_at_the_bound_providers_reap_interval(bound_app, monkeypatch) -> None:
    stub = _ReapStub(raise_error=False, reap_interval_seconds=7)
    monkeypatch.setattr(bound_app._sandbox_holder, "_sandbox", stub)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(reaper_mod.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        await run_sandbox_reap_loop()
    assert slept == [7, 7]
    assert stub.calls == 1


async def test_a_reap_loop_cancelled_while_an_act_s_abort_raises_ends(bound_app, monkeypatch) -> None:
    ledger_on_fakeredis(monkeypatch)
    sandbox = InMemorySandbox()
    sandbox.bind_policy(SandboxPolicy(egress="egress", isolation="none", scrub_transcript=False, durable=True))
    await sandbox.create_session(
        SandboxSessionSpec(image="img", workspace_key="ws-expired", durability="ephemeral", ttl_seconds=60)
    )
    monkeypatch.setattr(InMemorySandbox, "reap_interval_seconds", 0.01)
    monkeypatch.setattr(bound_app._sandbox_holder, "_sandbox", sandbox)
    ledger = sandbox.session_ledger
    aborting = asyncio.Event()

    async def failing_abort(*_args: object, **_kwargs: object) -> bool:
        aborting.set()
        await asyncio.sleep(0.05)
        raise ConnectionError("redis gone during the abort")

    monkeypatch.setattr(ledger, "abort", failing_abort)
    with (
        moved_clock(sandbox, datetime.now(UTC) + timedelta(seconds=120)),
        wrapped_primitive(sandbox, "_destroy_session_resources", raising(RuntimeError("destroy failed"))),
    ):
        task = asyncio.create_task(run_sandbox_reap_loop())
        await asyncio.wait_for(aborting.wait(), timeout=2.0)
        await asyncio.wait_for(cancel_and_wait(task), timeout=2.0)
    assert task.cancelled()


async def _expired_session_reaped_by_the_loop(
    bound_app: Any, monkeypatch: pytest.MonkeyPatch
) -> tuple[InMemorySandbox, datetime]:
    ledger_on_fakeredis(monkeypatch)
    sandbox = InMemorySandbox()
    sandbox.bind_policy(SandboxPolicy(egress="egress", isolation="none", scrub_transcript=False, durable=True))
    await sandbox.create_session(
        SandboxSessionSpec(image="img", workspace_key="ws-expired", durability="ephemeral", ttl_seconds=60)
    )
    monkeypatch.setattr(InMemorySandbox, "reap_interval_seconds", 0.01)
    monkeypatch.setattr(bound_app._sandbox_holder, "_sandbox", sandbox)
    return sandbox, datetime.now(UTC) + timedelta(seconds=120)


@pytest.mark.parametrize("hops", range(8))
async def test_a_reap_loop_cancelled_as_an_act_s_work_ends_ends(bound_app, monkeypatch, hops: int) -> None:
    sandbox, later = await _expired_session_reaped_by_the_loop(bound_app, monkeypatch)
    loop_task: asyncio.Task[None] | None = None
    stoppers: list[asyncio.Task[None]] = []

    def _stop_after(left: int) -> None:
        if left == 0:
            assert loop_task is not None
            stoppers.append(asyncio.create_task(cancel_and_wait(loop_task)))
        else:
            asyncio.get_running_loop().call_soon(_stop_after, left - 1)

    def _then_stop(original: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
        async def _destroy(*args: object, **kwargs: object) -> None:
            await original(*args, **kwargs)
            _stop_after(hops)

        return _destroy

    with moved_clock(sandbox, later), wrapped_primitive(sandbox, "_destroy_session_resources", _then_stop):
        loop_task = asyncio.create_task(run_sandbox_reap_loop())
        done, _ = await asyncio.wait([loop_task], timeout=2.0)
    assert done
    assert loop_task.cancelled()
    [stopper] = stoppers
    await asyncio.wait_for(stopper, timeout=2.0)


async def test_a_reap_loop_cancelled_while_a_lost_claim_s_work_dies_ends(bound_app, monkeypatch) -> None:
    sandbox, later = await _expired_session_reaped_by_the_loop(bound_app, monkeypatch)
    dying = asyncio.Event()

    async def _lost(*_args: object, **_kwargs: object) -> str:
        return "lost"

    def _slow_to_die(_original: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
        async def _destroy(*_args: object, **_kwargs: object) -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                dying.set()
                await asyncio.sleep(0.05)
                raise

        return _destroy

    monkeypatch.setattr(sandbox.session_ledger, "renew", _lost)
    with (
        moved_clock(sandbox, later),
        overridden_settings(sandbox, create_timeout_seconds=0.03),
        wrapped_primitive(sandbox, "_destroy_session_resources", _slow_to_die),
    ):
        task = asyncio.create_task(run_sandbox_reap_loop())
        await asyncio.wait_for(dying.wait(), timeout=2.0)
        await asyncio.wait_for(cancel_and_wait(task), timeout=2.0)
    assert task.cancelled()
