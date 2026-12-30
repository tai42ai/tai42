"""The session actor's ``bring_compute_up`` creates its session on the provider the session suite runs on."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.sandbox import SandboxPolicy
from tai42_contract.sessions import AgentTemplate

from tai42_skeleton.sessions.actor import compute
from tai42_skeleton.sessions.actor.compute import bring_compute_up
from tai42_skeleton.sessions.actor.held import HeldSession, Hold

from ._scripted_kind import ScriptedKind
from .conftest import PreparingSandbox

_DURABLE_POLICY = SandboxPolicy(egress="egress", isolation="none", scrub_transcript=False, durable=True)


async def test_bring_compute_up_creates_the_session_on_the_suite_s_provider(
    ledger_redis: object, open_reach: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = PreparingSandbox()
    sandbox.bind_policy(_DURABLE_POLICY)
    monkeypatch.setattr(
        compute, "tai42_app", SimpleNamespace(sandboxes=SimpleNamespace(require_sandbox=lambda: sandbox))
    )
    held = HeldSession(
        session_id="s-1",
        hold=Hold("t-1"),
        kind=cast(Any, ScriptedKind("scripted")),
        template=AgentTemplate(name="assistant", version=1, kind="scripted", instructions="be brief"),
        record=cast(
            Any,
            SimpleNamespace(
                network="egress",
                cpu=None,
                memory_mb=None,
                disk_class=None,
                sandbox_session_id=None,
                owner="user:alice",
            ),
        ),
    )

    sandbox_session_id = await bring_compute_up(held, failure_code="wake_failed")

    assert sandbox.created_keys == ["s-1"]
    (compute_object,) = sandbox.objects.values()
    assert (compute_object.workspace_key, compute_object.durability) == ("s-1", "persistent")
    assert held.sandbox is not None
    assert held.sandbox.id == sandbox_session_id
