"""The async half of a sandbox provider's registration: its recovery, at the boot and after every reload."""

from __future__ import annotations

import logging

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import SandboxPolicy, SandboxSessionSpec
from tai42_kit.sandbox import ManagedSandbox, recovery
from tests._process_app import run_in_app_context
from tests.app._stored_config import stub_stored_config

from tai42_skeleton.app.instance import app
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.sandbox import recover_registered_sandbox

from .in_memory_provider import InMemorySandbox

_OPEN_POLICY = SandboxPolicy(egress="egress", isolation="none", scrub_transcript=False, durable=True)
_MANIFEST = {"default_routers": "none", "sandbox_module": f"{__package__}.registering_provider"}


@pytest.fixture
def provider(ledger_redis: object, monkeypatch: pytest.MonkeyPatch) -> InMemorySandbox:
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
        await recover_registered_sandbox()
    assert await provider.session_ledger.read_row(lost.id) is None
    logged = [rec for rec in caplog.records if f"no compute for the running row {lost.id}" in rec.getMessage()]
    assert [rec.levelno for rec in logged] == [logging.WARNING]


async def test_no_provider_makes_the_recovery_a_no_op(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app._sandbox_holder, "_sandbox", None)
    with tai42_app.bound(app):
        await recover_registered_sandbox()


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


async def _reload(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run a real reload on the manifest the app booted on."""
    stub_stored_config(monkeypatch, manifest=dict(_MANIFEST), env={"ACCESS_CONTROL_ENABLE": "false"})
    await reload_gate.run(app.admin.reload_config, reimports=True)


@pytest.mark.usefixtures("process_env_restored", "ledger_redis")
def test_the_boot_and_each_reload_recover_the_provider_their_generation_registered(
    monkeypatch: pytest.MonkeyPatch, recoveries: list[tuple[ManagedSandbox, bool]]
) -> None:
    async def body() -> None:
        booted = app.sandboxes.sandbox
        assert recoveries == [(booted, False)]
        assert app._sandbox_reaper_task is not None
        await _reload(monkeypatch)
        reloaded = app.sandboxes.sandbox
        assert reloaded is not booted
        assert [sandbox for sandbox, _ in recoveries] == [booted, reloaded]

    run_in_app_context(_MANIFEST, body)


@pytest.mark.usefixtures("process_env_restored", "ledger_redis")
def test_a_failed_recovery_fails_the_boot_before_the_reap_loop_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recovery, "recover_orphans", _refuse)
    spawned: list[str] = []
    monkeypatch.setattr(app, "_spawn_sandbox_reaper", lambda: spawned.append("reaper"))

    async def body() -> None:
        raise AssertionError("the boot went on past a failed recovery")

    with pytest.raises(RuntimeError, match=r"lifecycle handlers failed: recover_registered_sandbox: .*refused"):
        run_in_app_context(_MANIFEST, body)
    assert spawned == []


@pytest.mark.usefixtures("process_env_restored", "ledger_redis", "recoveries")
def test_a_recovery_that_fails_after_a_reload_is_logged_at_error_and_the_new_generation_serves(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def body() -> None:
        booted = app.sandboxes.sandbox
        monkeypatch.setattr(recovery, "recover_orphans", _refuse)
        with caplog.at_level(logging.ERROR):
            await _reload(monkeypatch)
        assert app.sandboxes.sandbox is not booted
        assert any(
            rec.levelno == logging.ERROR and "recover_registered_sandbox: recovery refused" in rec.getMessage()
            for rec in caplog.records
        )

    run_in_app_context(_MANIFEST, body)
