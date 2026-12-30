"""What a sandbox provider's registration starts at the boot and after every reload: recovery, reach, reap loop."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import ProviderCapabilities, SandboxError, SandboxPolicy, SandboxSessionSpec
from tai42_kit.sandbox import ManagedSandbox, ReachPolicy, reach_in_force, recovery
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tests._process_app import run_in_app_context
from tests.app._interval_loop import run_reload

from tai42_skeleton.app.instance import app
from tai42_skeleton.operations.sandbox import sandbox_info
from tai42_skeleton.sandbox import recover_and_reach_registered_sandbox

from .in_memory_provider import InMemorySandbox

_OPEN_POLICY = SandboxPolicy(egress="egress", isolation="none", scrub_transcript=False, durable=True)
_NO_PROVIDER = {"default_routers": "none"}
_MANIFEST = {**_NO_PROVIDER, "sandbox_module": f"{__package__}.registering_provider"}
_OTHER_PROVIDER = {**_NO_PROVIDER, "sandbox_module": f"{__package__}.registering_other_provider"}


@pytest.fixture
def provider(ledger_redis: object, open_reach: None, monkeypatch: pytest.MonkeyPatch) -> InMemorySandbox:
    sandbox = InMemorySandbox()
    sandbox.bind_policy(_OPEN_POLICY)
    monkeypatch.setattr(app._sandbox_holder, "_sandbox", sandbox)
    return sandbox


async def test_the_recovery_settles_the_registered_provider_s_rows_and_each_act_is_logged_once(
    provider: InMemorySandbox, caplog: pytest.LogCaptureFixture
) -> None:
    lost = await provider.create_session(
        SandboxSessionSpec(
            image="img", workspace_key="ws-lost", durability="ephemeral", ttl_seconds=60, home_path="/home/user"
        )
    )
    provider.objects.clear()
    with caplog.at_level(logging.INFO), tai42_app.bound(app):
        await recover_and_reach_registered_sandbox()
    assert await provider.session_ledger.read_row(lost.id) is None
    logged = [rec for rec in caplog.records if f"no compute for the running row {lost.id}" in rec.getMessage()]
    assert [rec.levelno for rec in logged] == [logging.WARNING]


async def test_no_provider_makes_the_recovery_a_no_op(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app._sandbox_holder, "_sandbox", None)
    with tai42_app.bound(app):
        await recover_and_reach_registered_sandbox()


async def test_the_reach_is_built_and_applied_after_the_recovery(
    provider: InMemorySandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    async def recover(sandbox: ManagedSandbox) -> list[str]:
        order.append("recovery")
        return []

    async def apply(reach: ReachPolicy) -> list[str]:
        order.append("apply")
        return []

    monkeypatch.setattr(recovery, "recover_orphans", recover)
    monkeypatch.setattr(provider, "_apply_reach_policy", apply)
    monkeypatch.setenv("TAI_SANDBOX_EGRESS_ALLOW", '["192.0.2.0/24"]')
    reset_all_settings()
    with tai42_app.bound(app):
        await recover_and_reach_registered_sandbox()
    assert order == ["recovery", "apply"]
    assert reach_in_force().public_reach.is_list


async def test_a_failed_recovery_still_builds_and_applies_the_reach_then_raises(
    provider: InMemorySandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recovery, "recover_orphans", _refuse)
    monkeypatch.setenv("TAI_SANDBOX_EGRESS_ALLOW", '["192.0.2.0/24"]')
    reset_all_settings()
    with tai42_app.bound(app), pytest.raises(SandboxError, match="recovery refused"):
        await recover_and_reach_registered_sandbox()
    assert provider.applied_reaches == [reach_in_force()]
    assert reach_in_force().public_reach.is_list


async def test_a_failed_recovery_and_a_failed_apply_are_raised_together(
    provider: InMemorySandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreadable(reach: ReachPolicy) -> list[str]:
        raise RuntimeError("a record could not be read")

    monkeypatch.setattr(recovery, "recover_orphans", _refuse)
    monkeypatch.setattr(provider, "_apply_reach_policy", unreadable)
    monkeypatch.setenv("TAI_SANDBOX_EGRESS_ALLOW", '["192.0.2.0/24"]')
    reset_all_settings()
    with tai42_app.bound(app), pytest.raises(SandboxError) as raised:
        await recover_and_reach_registered_sandbox()
    assert isinstance(raised.value, ExceptionGroup)
    assert [str(error) for error in raised.value.exceptions] == ["recovery refused", "a record could not be read"]


async def test_a_cancelled_recovery_builds_no_reach_and_the_cancellation_goes_on(
    provider: InMemorySandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cancelled(_sandbox: ManagedSandbox) -> list[str]:
        raise asyncio.CancelledError

    monkeypatch.setattr(recovery, "recover_orphans", cancelled)
    with tai42_app.bound(app), pytest.raises(asyncio.CancelledError):
        await recover_and_reach_registered_sandbox()
    assert provider.applied_reaches == []


@pytest.fixture
def recoveries(monkeypatch: pytest.MonkeyPatch) -> list[tuple[ManagedSandbox, bool]]:
    """Each recovery run: the provider it ran on, and whether the process's reap loop was started by then."""
    ran: list[tuple[ManagedSandbox, bool]] = []

    async def record(sandbox: ManagedSandbox) -> list[str]:
        ran.append((sandbox, app._sandbox_reaper_task is not None))
        return []

    monkeypatch.setattr(recovery, "recover_orphans", record)
    return ran


async def _refuse(_sandbox: ManagedSandbox) -> list[str]:
    raise RuntimeError("recovery refused")


def _the_running_loop() -> asyncio.Task[None]:
    """The process's reap loop, running."""
    task = app._sandbox_reaper_task
    assert task is not None
    assert not task.done()
    return task


@pytest.mark.usefixtures("process_env_restored", "ledger_redis")
def test_the_boot_and_each_reload_recover_the_provider_their_generation_registered(
    monkeypatch: pytest.MonkeyPatch, recoveries: list[tuple[ManagedSandbox, bool]]
) -> None:
    async def body() -> None:
        booted = app.sandboxes.sandbox
        assert recoveries == [(booted, False)]
        assert app._sandbox_reaper_task is not None
        assert isinstance(booted, InMemorySandbox)
        assert booted.applied_reaches == [reach_in_force()]
        await run_reload(monkeypatch, _MANIFEST)
        reloaded = app.sandboxes.sandbox
        assert reloaded is not booted
        assert [sandbox for sandbox, _ in recoveries] == [booted, reloaded]

    run_in_app_context(_MANIFEST, body)


@pytest.mark.usefixtures("process_env_restored", "ledger_redis")
def test_a_failed_recovery_fails_the_boot_and_leaves_no_reap_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recovery, "recover_orphans", _refuse)

    async def body() -> None:
        raise AssertionError("the boot went on past a failed recovery")

    with pytest.raises(
        RuntimeError, match=r"lifecycle handlers failed: recover_and_reach_registered_sandbox: .*refused"
    ):
        run_in_app_context(_MANIFEST, body)
    assert app._sandbox_reaper_task is None


@pytest.mark.usefixtures("process_env_restored", "ledger_redis", "recoveries")
def test_a_settings_reload_builds_the_reach_anew_and_applies_it_to_the_new_generations_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def body() -> None:
        booted = reach_in_force()
        monkeypatch.setenv("TAI_SANDBOX_EGRESS_ALLOW", '["192.0.2.0/24"]')
        await run_reload(monkeypatch, _MANIFEST)
        reloaded = app.sandboxes.sandbox
        assert isinstance(reloaded, InMemorySandbox)
        assert reloaded.applied_reaches == [reach_in_force()]
        assert not booted.public_reach.is_list
        assert reach_in_force().public_reach.is_list

    run_in_app_context(_MANIFEST, body)


@pytest.mark.usefixtures("process_env_restored", "ledger_redis", "recoveries")
def test_a_reload_whose_inputs_are_the_reachs_applies_nothing_and_keeps_the_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def body() -> None:
        booted = reach_in_force()
        await run_reload(monkeypatch, _MANIFEST)
        reloaded = app.sandboxes.sandbox
        assert isinstance(reloaded, InMemorySandbox)
        assert reloaded.applied_reaches == []
        assert reach_in_force() is booted

    run_in_app_context(_MANIFEST, body)


@pytest.mark.usefixtures("process_env_restored", "ledger_redis")
def test_a_reload_whose_recovery_fails_still_takes_the_new_allow_list(monkeypatch: pytest.MonkeyPatch) -> None:
    async def body() -> None:
        assert not reach_in_force().public_reach.is_list
        monkeypatch.setattr(recovery, "recover_orphans", _refuse)
        monkeypatch.setenv("TAI_SANDBOX_EGRESS_ALLOW", '["192.0.2.0/24"]')
        await run_reload(monkeypatch, _MANIFEST)
        reloaded = app.sandboxes.sandbox
        assert isinstance(reloaded, InMemorySandbox)
        assert reloaded.applied_reaches == [reach_in_force()]
        assert reach_in_force().public_reach.is_list

    run_in_app_context(_MANIFEST, body)


@pytest.mark.usefixtures("process_env_restored", "ledger_redis")
def test_a_provider_that_first_arrives_by_a_reload_whose_recovery_fails_gets_the_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def body() -> None:
        monkeypatch.setattr(recovery, "recover_orphans", _refuse)
        await run_reload(monkeypatch, _MANIFEST)
        arrived = app.sandboxes.sandbox
        assert isinstance(arrived, InMemorySandbox)
        assert arrived.applied_reaches == [reach_in_force()]

    run_in_app_context(_NO_PROVIDER, body)


@pytest.mark.usefixtures("process_env_restored", "ledger_redis")
def test_the_sandbox_read_answers_no_list_until_a_first_arriving_provider_s_reach_is_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    during: list[dict] = []

    async def recover(sandbox: ManagedSandbox) -> list[str]:
        assert app.sandboxes.sandbox is sandbox
        during.append(await sandbox_info())
        return []

    async def body() -> None:
        monkeypatch.setattr(recovery, "recover_orphans", recover)
        monkeypatch.setenv("TAI_SANDBOX_EGRESS_ALLOW", '["192.0.2.0/24"]')
        await run_reload(monkeypatch, _MANIFEST)
        assert [(info["present"], info["egress_allow_list"]) for info in during] == [(True, False)]
        assert (await sandbox_info())["egress_allow_list"] is True

    run_in_app_context(_NO_PROVIDER, body)


@pytest.mark.usefixtures("process_env_restored", "ledger_redis", "recoveries")
def test_a_failed_apply_fails_the_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreadable(self: InMemorySandbox, reach: ReachPolicy) -> list[str]:
        raise RuntimeError("a record could not be read")

    monkeypatch.setattr(InMemorySandbox, "_apply_reach_policy", unreadable)

    async def body() -> None:
        raise AssertionError("the boot went on past a failed apply")

    with pytest.raises(RuntimeError, match=r"recover_and_reach_registered_sandbox: .*a record could not be read"):
        run_in_app_context(_MANIFEST, body)


@pytest.mark.usefixtures("process_env_restored", "ledger_redis", "recoveries")
def test_a_recovery_that_fails_after_a_reload_is_logged_at_error_and_the_new_generation_serves(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def body() -> None:
        booted = app.sandboxes.sandbox
        monkeypatch.setattr(recovery, "recover_orphans", _refuse)
        with caplog.at_level(logging.ERROR):
            await run_reload(monkeypatch, _MANIFEST)
        assert app.sandboxes.sandbox is not booted
        _the_running_loop()
        assert any(
            rec.levelno == logging.ERROR
            and "recover_and_reach_registered_sandbox: " in rec.getMessage()
            and "the recovery: " in rec.getMessage()
            and "recovery refused" in rec.getMessage()
            for rec in caplog.records
        )

    run_in_app_context(_MANIFEST, body)


class _Reaps:
    """The reap act of every provider, recorded: the provider each ran on, the next one held where asked."""

    def __init__(self) -> None:
        self.ran: list[ManagedSandbox] = []
        self.hold_next = False
        self.holding = asyncio.Event()
        self.cancelled = False

    async def reap(self, sandbox: ManagedSandbox) -> list[str]:
        self.ran.append(sandbox)
        if self.hold_next:
            self.hold_next = False
            self.holding.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        return []

    async def reached(self, condition: Callable[[], bool]) -> None:
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while not condition():
                await asyncio.sleep(0.005)


_NEVER_TICKS = 3600.0
_TICKS_FAST = 0.01


@pytest.fixture
def reaps(monkeypatch: pytest.MonkeyPatch, recoveries: list[tuple[ManagedSandbox, bool]]) -> _Reaps:
    recorded = _Reaps()

    async def reap(sandbox: ManagedSandbox) -> list[str]:
        return await recorded.reap(sandbox)

    monkeypatch.setattr(ManagedSandbox, "reap", reap)
    monkeypatch.setattr(ManagedSandbox, "reap_interval_seconds", _TICKS_FAST)
    return recorded


@pytest.mark.usefixtures("process_env_restored", "ledger_redis")
def test_a_provider_that_first_arrives_by_a_reload_is_reaped(monkeypatch: pytest.MonkeyPatch, reaps: _Reaps) -> None:
    async def body() -> None:
        assert app._sandbox_reaper_task is None
        await run_reload(monkeypatch, _MANIFEST)
        _the_running_loop()
        await reaps.reached(lambda: app.sandboxes.sandbox in reaps.ran)

    run_in_app_context(_NO_PROVIDER, body)
    assert app._sandbox_reaper_task is None


@pytest.mark.usefixtures("process_env_restored", "ledger_redis")
def test_a_reach_whose_first_build_failed_on_a_reload_is_built_by_the_reap_loop(
    monkeypatch: pytest.MonkeyPatch, reaps: _Reaps
) -> None:
    answer = InMemorySandbox.capabilities
    failures = [SandboxError("the engine gave no answer")]

    async def capabilities(self: InMemorySandbox) -> ProviderCapabilities:
        if failures:
            raise failures.pop()
        return await answer(self)

    monkeypatch.setattr(InMemorySandbox, "capabilities", capabilities)

    async def body() -> None:
        await run_reload(monkeypatch, _MANIFEST)
        assert failures == []
        arrived = app.sandboxes.sandbox
        assert isinstance(arrived, InMemorySandbox)
        await reaps.reached(lambda: arrived.applied_reaches != [])
        assert arrived.applied_reaches == [reach_in_force()]

    run_in_app_context(_NO_PROVIDER, body)


@pytest.mark.usefixtures("process_env_restored", "ledger_redis")
def test_a_reload_that_leaves_no_provider_ends_the_reap_loop(monkeypatch: pytest.MonkeyPatch, reaps: _Reaps) -> None:
    async def body() -> None:
        booted = _the_running_loop()
        await run_reload(monkeypatch, _NO_PROVIDER)
        assert booted.cancelled()
        assert app._sandbox_reaper_task is None
        assert app.dead_perpetual_task() is None

    run_in_app_context(_MANIFEST, body)


@pytest.mark.usefixtures("process_env_restored", "ledger_redis")
def test_a_reload_that_replaces_the_provider_reaps_the_new_one_alone(
    monkeypatch: pytest.MonkeyPatch, reaps: _Reaps
) -> None:
    async def body() -> None:
        booted_loop = _the_running_loop()
        await run_reload(monkeypatch, _OTHER_PROVIDER)
        assert booted_loop.cancelled()
        _the_running_loop()
        replacing = app.sandboxes.sandbox
        assert type(replacing).__name__ == "OtherInMemorySandbox"
        reaps.ran.clear()
        await reaps.reached(lambda: len(reaps.ran) >= 3)
        assert all(sandbox is replacing for sandbox in reaps.ran)

    run_in_app_context(_MANIFEST, body)


@pytest.mark.usefixtures("process_env_restored", "ledger_redis")
def test_a_reload_s_reap_interval_is_the_one_the_loop_ticks_at(monkeypatch: pytest.MonkeyPatch, reaps: _Reaps) -> None:
    monkeypatch.setattr(ManagedSandbox, "reap_interval_seconds", _NEVER_TICKS)

    async def body() -> None:
        # The booted loop's first step reads its interval.
        await asyncio.sleep(0)
        monkeypatch.setattr(ManagedSandbox, "reap_interval_seconds", _TICKS_FAST)
        await run_reload(monkeypatch, _MANIFEST)
        await reaps.reached(lambda: app.sandboxes.sandbox in reaps.ran)

    run_in_app_context(_MANIFEST, body)


@pytest.mark.usefixtures("process_env_restored", "ledger_redis")
def test_a_reload_while_an_act_runs_cancels_it_and_the_new_generation_s_loop_reaps(
    monkeypatch: pytest.MonkeyPatch, reaps: _Reaps
) -> None:
    reaps.hold_next = True

    async def body() -> None:
        booted_loop = _the_running_loop()
        await asyncio.wait_for(reaps.holding.wait(), timeout=WAIT_TIMEOUT_S)
        await run_reload(monkeypatch, _MANIFEST)
        assert reaps.cancelled
        assert booted_loop.cancelled()
        assert _the_running_loop() is not booted_loop
        await reaps.reached(lambda: app.sandboxes.sandbox in reaps.ran)

    run_in_app_context(_MANIFEST, body)


@pytest.mark.usefixtures("process_env_restored", "ledger_redis")
def test_the_shutdown_ends_the_loop_a_reload_started_while_its_act_runs(
    monkeypatch: pytest.MonkeyPatch, reaps: _Reaps
) -> None:
    started: list[asyncio.Task[None]] = []

    async def body() -> None:
        await run_reload(monkeypatch, _MANIFEST)
        started.append(_the_running_loop())
        reaps.hold_next = True
        await asyncio.wait_for(reaps.holding.wait(), timeout=WAIT_TIMEOUT_S)

    run_in_app_context(_NO_PROVIDER, body)
    [loop_task] = started
    assert reaps.cancelled
    assert loop_task.cancelled()
    assert app._sandbox_reaper_task is None
