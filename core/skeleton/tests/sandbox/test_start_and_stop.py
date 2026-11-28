"""The sandbox act of the app's start: the recovery, before the reaper."""

from __future__ import annotations

import logging

import pytest
from tai42_contract.sandbox import SandboxPolicy, SandboxSessionSpec

from tai42_skeleton.app.instance import build_app

from .in_memory_provider import InMemorySandbox, ledger_on_fakeredis

_OPEN_POLICY = SandboxPolicy(egress="egress", isolation="none", scrub_transcript=False, durable=True)


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> InMemorySandbox:
    ledger_on_fakeredis(monkeypatch)
    sandbox = InMemorySandbox()
    sandbox.bind_policy(_OPEN_POLICY)
    return sandbox


async def test_the_start_runs_the_recovery_and_logs_each_act(provider, monkeypatch, caplog) -> None:
    lost = await provider.create_session(
        SandboxSessionSpec(image="img", workspace_key="ws-lost", durability="ephemeral", ttl_seconds=60)
    )
    await provider.held_sessions.end(lost.id)
    provider.objects.clear()
    app = build_app()
    monkeypatch.setattr(app._sandbox_holder, "_sandbox", provider)
    with caplog.at_level(logging.INFO):
        await app._recover_sandbox_orphans()
    assert await provider.session_ledger.read_row(lost.id) is None
    assert any(
        "sandbox recovery at start: the provider lists no object for the running row" in rec.message
        for rec in caplog.records
    )


async def test_a_failed_recovery_fails_the_start(provider, monkeypatch) -> None:
    async def _refuse() -> list[str]:
        raise RuntimeError("recovery refused")

    monkeypatch.setattr(provider, "recover_orphans", _refuse)
    app = build_app()
    monkeypatch.setattr(app._sandbox_holder, "_sandbox", provider)
    with pytest.raises(RuntimeError, match="recovery refused"):
        await app._recover_sandbox_orphans()


async def test_no_provider_makes_the_start_s_recovery_a_no_op(monkeypatch) -> None:
    app = build_app()
    monkeypatch.setattr(app._sandbox_holder, "_sandbox", None)
    await app._recover_sandbox_orphans()
