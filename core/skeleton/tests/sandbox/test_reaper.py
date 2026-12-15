"""The periodic sandbox reap loop: its interval acts in order, the reach's build, a failed act survived, its cancel."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.sandbox import SandboxPolicy, SandboxSessionSpec
from tai42_kit.sandbox import ProviderRef, ReachEntry, ReachPolicy, put_reach_in_force, reach_in_force
from tai42_kit.sandbox.claims import Claim
from tai42_kit.sandbox.conformance_harness import moved_clock, no_claim_to_lose, overridden_settings, wrapped_primitive
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tests._process_app import bind_app_with_empty_manifest

import tai42_skeleton.sandbox.reaper as reaper_mod
from tai42_skeleton.sandbox.reaper import run_sandbox_reap_loop
from tai42_skeleton.utils.tasks import cancel_and_wait

from .in_memory_provider import InMemorySandbox


class _ReapStub:
    """A stub provider whose three interval acts are scripted: the retention, the last act of a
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
        self.fired.set()
        return ["sha256:old"]

    async def recover_orphans(self) -> list[str]:
        self.acts.append("recovery")
        return ["removed the creating row r1 on workspace w1 whose claim lapsed"]


@pytest.fixture
def bound_app(monkeypatch: pytest.MonkeyPatch):
    app = bind_app_with_empty_manifest(monkeypatch)
    return app


async def _run_until_fired(stub: _ReapStub) -> asyncio.Task[None]:
    task = asyncio.create_task(run_sandbox_reap_loop())
    try:
        await asyncio.wait_for(stub.fired.wait(), timeout=WAIT_TIMEOUT_S)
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
    assert not any("removed the creating row r1" in rec.message for rec in caplog.records)
    assert stub.acts[:3] == ["reap", "recovery", "retention"]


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

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        await run_sandbox_reap_loop()
    assert slept == [7, 7]
    assert stub.calls == 1


def _spec(key: str) -> SandboxSessionSpec:
    return SandboxSessionSpec(
        image="img", workspace_key=key, durability="ephemeral", ttl_seconds=60, home_path="/home/user"
    )


@pytest.fixture
def ticking(bound_app: Any, ledger_redis: object, open_reach: None, monkeypatch: pytest.MonkeyPatch) -> InMemorySandbox:
    """The bound provider on a ledger, ticking fast."""
    sandbox = InMemorySandbox()
    sandbox.bind_policy(SandboxPolicy(egress="egress", isolation="none", scrub_transcript=False, durable=True))
    monkeypatch.setattr(InMemorySandbox, "reap_interval_seconds", 0.01)
    monkeypatch.setattr(bound_app._sandbox_holder, "_sandbox", sandbox)
    return sandbox


async def _a_lapsed_create(sandbox: InMemorySandbox) -> str:
    """The id of a ``creating`` row whose claim lapsed, its compute up."""
    row = SessionRow(
        id="lapsed-1",
        workspace_key="ws-lapsed",
        state="creating",
        durability="ephemeral",
        state_cause=None,
        state_detail=None,
        image="img",
        cache_key=None,
        spec_digest="sha256:0",
        network="none",
        isolation="none",
        cpu=None,
        memory_mb=None,
        home_path="/home/user",
        ttl_seconds=60,
        expires_at=None,
        created_at="2020-01-01T00:00:00+00:00",
        workspace_path=None,
        provider_ref=None,
        labels={},
    )
    await sandbox.session_ledger.take_for_create(row, Claim.new(0.02))
    await sandbox._create_compute(row, _spec(row.workspace_key), (), None, no_claim_to_lose)
    await asyncio.sleep(0.1)
    return row.id


@contextlib.asynccontextmanager
async def _work(sandbox: InMemorySandbox, act: str) -> AsyncIterator[str]:
    """The id of the one row ``act`` ends on the next tick, each by a destroy of its compute."""
    if act == "recovery":
        yield await _a_lapsed_create(sandbox)
        return
    session = await sandbox.create_session(_spec("ws-expired"))
    with moved_clock(sandbox, datetime.now(UTC) + timedelta(seconds=120)):
        yield session.id


@pytest.mark.parametrize("act", ["reap", "recovery"])
async def test_a_tick_ends_what_each_act_finds_to_end(ticking: InMemorySandbox, act: str) -> None:
    async with _work(ticking, act) as row_id:
        loop_task = asyncio.create_task(run_sandbox_reap_loop())
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while await ticking.session_ledger.read_row(row_id) is not None:
                await asyncio.sleep(0.01)
        await cancel_and_wait(loop_task)
    assert ticking.objects == {}


@pytest.mark.parametrize("act", ["reap", "recovery"])
@pytest.mark.parametrize("hops", range(8))
async def test_a_reap_loop_cancelled_as_an_act_s_work_ends_ends(ticking: InMemorySandbox, act: str, hops: int) -> None:
    loop_task: asyncio.Task[None] | None = None
    stoppers: list[asyncio.Task[None]] = []

    def _stop_after(left: int) -> None:
        if left == 0:
            assert loop_task is not None
            stoppers.append(asyncio.create_task(cancel_and_wait(loop_task)))
        else:
            asyncio.get_running_loop().call_soon(_stop_after, left - 1)

    def _then_stop(original: Callable[..., Awaitable[bool]]) -> Callable[..., Awaitable[bool]]:
        async def _destroy(provider_ref: ProviderRef) -> bool:
            ended = await original(provider_ref)
            _stop_after(hops)
            return ended

        return _destroy

    async with _work(ticking, act):
        with wrapped_primitive(ticking, "_destroy_compute", _then_stop):
            loop_task = asyncio.create_task(run_sandbox_reap_loop())
            done, _ = await asyncio.wait([loop_task], timeout=WAIT_TIMEOUT_S)
    assert done
    assert loop_task.cancelled()
    [stopper] = stoppers
    await asyncio.wait_for(stopper, timeout=WAIT_TIMEOUT_S)


@pytest.mark.parametrize("act", ["reap", "recovery"])
async def test_a_reap_loop_cancelled_while_an_act_works_ends(ticking: InMemorySandbox, act: str) -> None:
    working = asyncio.Event()

    def _never_done(_original: Callable[..., Awaitable[bool]]) -> Callable[..., Awaitable[bool]]:
        async def _destroy(_provider_ref: ProviderRef) -> bool:
            working.set()
            await asyncio.Event().wait()
            return True

        return _destroy

    async with _work(ticking, act):
        with wrapped_primitive(ticking, "_destroy_compute", _never_done):
            task = asyncio.create_task(run_sandbox_reap_loop())
            await asyncio.wait_for(working.wait(), timeout=WAIT_TIMEOUT_S)
            await asyncio.wait_for(cancel_and_wait(task), timeout=WAIT_TIMEOUT_S)
    assert task.cancelled()


async def test_a_reap_loop_cancelled_while_a_lost_claim_s_work_dies_ends(
    ticking: InMemorySandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    dying = asyncio.Event()

    async def _lost(*_args: object, **_kwargs: object) -> bool:
        return False

    def _slow_to_die(_original: Callable[..., Awaitable[bool]]) -> Callable[..., Awaitable[bool]]:
        async def _destroy(_provider_ref: ProviderRef) -> bool:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                dying.set()
                await asyncio.sleep(0.05)
                raise
            return True

        return _destroy

    async with _work(ticking, "recovery"):
        monkeypatch.setattr(ticking.session_ledger, "renew", _lost)
        with (
            overridden_settings(ticking, create_timeout_seconds=0.03),
            wrapped_primitive(ticking, "_destroy_compute", _slow_to_die),
        ):
            task = asyncio.create_task(run_sandbox_reap_loop())
            await asyncio.wait_for(dying.wait(), timeout=WAIT_TIMEOUT_S)
            await asyncio.wait_for(cancel_and_wait(task), timeout=WAIT_TIMEOUT_S)
    assert task.cancelled()


async def test_a_tick_builds_the_reach_while_an_entry_of_it_did_not_build_and_applies_the_change(
    ticking: InMemorySandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    unbuilt = ReachEntry("agent kind broken", error="agent kind broken declares no valid engine hosts: no region")
    put_reach_in_force(ReachPolicy(allow_list=(), engine_hosts=(), unread_kinds=(unbuilt,)))
    loop_task = asyncio.create_task(run_sandbox_reap_loop())
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while not ticking.applied_reaches:
            await asyncio.sleep(0.01)
    await cancel_and_wait(loop_task)
    assert reach_in_force().unbuilt == ()
    assert ticking.applied_reaches == [reach_in_force()]


async def test_a_tick_whose_reach_act_fails_logs_it_and_the_loop_goes_on(
    ticking: InMemorySandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    unbuilt = ReachEntry("agent kind broken", error="agent kind broken declares no valid engine hosts: no region")
    put_reach_in_force(ReachPolicy(allow_list=(), engine_hosts=(), unread_kinds=(unbuilt,)))
    applies: list[ReachPolicy] = []

    async def unreadable(reach: ReachPolicy) -> list[str]:
        applies.append(reach)
        raise RuntimeError("a record could not be read")

    monkeypatch.setattr(ticking, "_apply_reach_policy", unreadable)
    with caplog.at_level(logging.ERROR, logger=reaper_mod.__name__):
        loop_task = asyncio.create_task(run_sandbox_reap_loop())
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while not applies:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert not loop_task.done()
        await cancel_and_wait(loop_task)
    assert any("the reach act failed" in rec.message for rec in caplog.records)
