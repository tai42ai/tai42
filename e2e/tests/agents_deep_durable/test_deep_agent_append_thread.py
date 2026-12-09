"""``append_thread_messages`` takes NO sandbox — the checkpoint-only history write.

The durable run/astream drive carries a HARD sandbox dependency, but ``append_thread_messages``
is a checkpoint-only write that never calls ``require_sandbox`` (``session=None``, the non-sandbox
``StateBackend``). This asserts that end to end on the messaging-bridge stack, which registers
``langchain_deep_agent`` alongside the conversations door but installs NO sandbox provider.

A MANUAL-mode inbound runs no target turn: its record is silent and its ``target_action`` is
``"none"``. After a flip to agent mode the next inbound reads that line in ``turn.unseen``, and the
bridge appends it to the deep agent's thread memory via ``append_thread_messages`` right before the
run, recording on the turn's record the lines it appended (``memory_appended``). The run itself then raises
``SandboxUnavailableError`` (no provider), but it was STARTED — its record's ``target_action`` is
``"started"`` — and the bridge starts the run only after the memory append succeeded (a failed
append ends the turn as ``memory append failed`` with the target not started). So a started,
record that appended the manual line proves the append path is genuinely sandbox-free. The turn
after that failed one appends only the failed turn's line: the failed turn already recorded the
manual line as appended, so the memory holds each exchange once.

This is the ONE leg on the bridge stack (auth-on, conversations, backend, no sandbox) — the only
foundation composition that reaches the deep agent's ``append_thread_messages`` door AND runs it
without a sandbox. The bearer/session-cred and durable-workspace legs need a sandbox provider,
which no bridge-door stack composes; they ride the fake-sandbox durable stack instead.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.settings import HarnessSettings
from tai42_e2e.stack import TaiStack

# Auth-on bridge stack + scripted-LLM + channel stubs are the mock leg; step aside on any real
# seam that would break the scripting/stubs.
pytestmark = [
    pytest.mark.skipif(
        HarnessSettings().is_real("llm") or HarnessSettings().is_real("claude_agent"),
        reason="the scripted-LLM bridge stack is the mock leg; the real leg runs under TAI_E2E_REAL",
    ),
    pytest.mark.needs(
        "kind:identity",
        "setting:agent:langchain_deep_agent",
        "setting:conversations:redis",
        "setting:no-sandbox-provider",
        "setting:seeded-access-control",
    ),
]

_AGENT = "langchain_deep_agent"


async def _mint_key(stack: TaiStack, root_token: str, user_id: str) -> str:
    created = (
        await stack.api(port=stack.port_b)
        .with_token(root_token)
        .post(
            "/api/auth/api-keys",
            json={"user_id": user_id, "description": "e2e deep-append key", "scopes": ["e2e-all"]},
        )
    )
    raw = created["api_key"] if isinstance(created, dict) else created
    assert isinstance(raw, str), f"unexpected mint response: {created!r}"
    assert raw.startswith("sk-"), f"unexpected mint token: {raw!r}"
    return raw


async def test_memory_catch_up_to_the_deep_agent_needs_no_sandbox(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, root_token = bridge_stack
    api = stack.api(port=stack.port_b).with_token(root_token)

    execution_user = uniq("deep-append-exec")
    await _mint_key(stack, root_token, execution_user)

    route_name = uniq("deep-append-route").replace("_", "-")
    # An api-door route to the deep-agent target, MANUAL from the start: a manual inbound runs no
    # agent turn.
    await api.post(
        f"/api/conversations/{route_name}",
        json={
            "door": "api",
            "target_kind": "agent",
            "target_name": _AGENT,
            "execution_key": execution_user,
            # An unreachable https loopback callback: both turns resolve inside their sync-wait
            # window, so the callback is never fired — the door only validates it is an absolute
            # https URL.
            "callback_url": "https://127.0.0.1:9/e2e-deep-append-callback",
            "initial_mode": "manual",
        },
    )

    end_user = uniq("deep-append-user")
    remembered = uniq("remember-this")
    # 1. A manual-mode inbound: silent, and its record says the target was not started.
    manual = await api.post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": end_user, "text": remembered, "wait_seconds": 20},
    )
    assert manual["answer"] is not None, f"the manual-mode turn did not resolve inline: {manual}"
    assert manual["answer"]["status"] == "silent", f"the manual-mode turn was not silent: {manual}"
    manual_record = await api.get(f"/api/conversations/{route_name}/messages/{manual['message_id']}")
    assert manual_record["target_action"] == "none", manual_record

    # 2. Flip the thread to agent mode.
    (thread,) = (await api.get(f"/api/conversations/{route_name}/threads"))["items"]
    await api.put(
        f"/api/conversations/{route_name}/thread/mode", json={"thread_id": thread["thread_id"], "mode": "agent"}
    )

    # 3. The next inbound catches the deep agent's memory up with the manual line, then enters the
    #    run, which fails on the missing sandbox. A started record that appended the manual line
    #    proves the catch-up append went through without a sandbox.
    resumed = await api.post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": end_user, "text": uniq("resume"), "wait_seconds": 20},
    )
    assert resumed["answer"] is not None, f"the agent-mode turn did not resolve inline: {resumed}"
    resumed_record = await api.get(f"/api/conversations/{route_name}/messages/{resumed['message_id']}")
    assert "memory append failed" not in json.dumps(resumed_record), (
        f"the memory catch-up to the deep agent did not run sandbox-free: {resumed_record}"
    )
    assert resumed_record["target_action"] == "started", (
        f"the agent-mode turn never started the run after the memory catch-up: {resumed_record}"
    )
    assert resumed_record["memory_appended"] == {
        "target_kind": "agent",
        "target_name": _AGENT,
        "lines": {manual["message_id"]: ["user"]},
    }, resumed_record

    # 4. The turn after the failed one owes the agent the failed turn's line only: it appends that
    #    line, records it and starts the run again.
    after = await api.post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": end_user, "text": uniq("after-failure"), "wait_seconds": 20},
    )
    assert after["answer"] is not None, f"the turn after the failed one did not resolve inline: {after}"
    after_record = await api.get(f"/api/conversations/{route_name}/messages/{after['message_id']}")
    assert "memory append failed" not in json.dumps(after_record), after_record
    assert after_record["target_action"] == "started", after_record
    assert after_record["memory_appended"] == {
        "target_kind": "agent",
        "target_name": _AGENT,
        "lines": {resumed["message_id"]: ["assistant"]},
    }, after_record
