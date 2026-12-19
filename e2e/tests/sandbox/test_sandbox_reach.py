"""The egress reach over the served stack: built and applied at boot, reapplied by a reload of the allow-list.

The process-based fake provider records each session's rule list in its compute's record, where these
cases read it; the sandbox read reports the tiers the provider enforces and whether the reach in force
is an allow-list's. Each case boots its own stack, since it changes the allow-list the stack serves; a
list the deployment's environment sets is never written over, so a reloaded list starts from none.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.manifests import build_sandbox_stack
from tai42_e2e.mcp import McpClient
from tai42_e2e.sandbox_probe_ops import sandbox_probe_on
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.sandbox_computes import compute_records
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING
from tai42_e2e_fixtures.sandbox_network import RULES_FIELD, rules_of_field, verdict

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs(
        "probe-tools",
        "process",
        "setting:tai42_e2e_fixtures.sandbox_provider",
        "topology:workers=1",
    ),
]

_ALLOW_SETTING = "TAI_SANDBOX_EGRESS_ALLOW"
# A documentation range the allow-list names, an address inside it, and a public address outside it.
_ALLOWED = "203.0.113.0/24"
_ALLOWED_ADDRESS = "203.0.113.9"
_OTHER_PUBLIC = "198.51.100.7"
# An entry overlapping a private range: it never builds, whatever the resolver answers.
_PRIVATE_ENTRY = "10.0.0.0/8"


def _allow_list_stack(res, variants):
    """``build_sandbox_stack`` booted with an allow-list of one documentation range."""
    config = build_sandbox_stack(res, variants)
    config.env[_ALLOW_SETTING] = json.dumps([_ALLOWED])
    return config


def _reached(stack: TaiStack, workspace_key: str, address: str) -> bool:
    """Whether the recorded rule list of ``workspace_key``'s one compute reaches ``address`` on port 443."""
    (record,) = compute_records(stack.config.env[ROOT_SETTING], workspace_key)
    return verdict(rules_of_field(record.fields[RULES_FIELD]), address, 443, "tcp") == "ACCEPT"


async def _egress_session(mcp: McpClient, workspace_key: str) -> str:
    created = await sandbox_probe_on(mcp, "create", workspace_key=workspace_key, durability="ephemeral")
    return created["session_id"]


async def _reload_allow_list(stack: TaiStack, entries: list[str]) -> None:
    """Write the allow-list; the reload it drives has applied the new reach when the write answers."""
    await stack.api().post("/api/config/env", json={"env": {_ALLOW_SETTING: json.dumps(entries)}})


async def test_the_reach_is_built_and_applied_at_boot(fresh_stack, uniq: Callable[[str], str]) -> None:
    stack: TaiStack = fresh_stack(_allow_list_stack)
    info = await stack.api().get("/api/sandbox")
    assert (info["tiers_enforced"], info["egress_allow_list"]) == (["none", "internal", "egress"], True), info
    key = uniq("reach-boot")
    async with stack.mcp() as mcp:
        session_id = await _egress_session(mcp, key)
        try:
            assert _reached(stack, key, _ALLOWED_ADDRESS)
            assert not _reached(stack, key, _OTHER_PUBLIC)
        finally:
            await sandbox_probe_on(mcp, "destroy", session_id=session_id)


async def test_a_reload_of_the_allow_list_reaches_a_running_session_and_the_read(
    fresh_stack, uniq: Callable[[str], str]
) -> None:
    stack: TaiStack = fresh_stack(build_sandbox_stack)
    assert (await stack.api().get("/api/sandbox"))["egress_allow_list"] is False
    key = uniq("reach-reload")
    async with stack.mcp() as mcp:
        session_id = await _egress_session(mcp, key)
        try:
            assert _reached(stack, key, _OTHER_PUBLIC)
            await _reload_allow_list(stack, [_ALLOWED])
            assert (await stack.api().get("/api/sandbox"))["egress_allow_list"] is True
            assert _reached(stack, key, _ALLOWED_ADDRESS)
            assert not _reached(stack, key, _OTHER_PUBLIC)
            assert (await sandbox_probe_on(mcp, "info", session_id=session_id))["state"] == "running"
        finally:
            await sandbox_probe_on(mcp, "destroy", session_id=session_id)


async def test_an_entry_that_does_not_build_refuses_the_egress_create_with_its_text(
    fresh_stack, uniq: Callable[[str], str]
) -> None:
    stack: TaiStack = fresh_stack(build_sandbox_stack)
    key = uniq("reach-unbuilt")
    async with stack.mcp() as mcp:
        session_id = await _egress_session(mcp, key)
        try:
            await _reload_allow_list(stack, [_ALLOWED, _PRIVATE_ENTRY])
            refused = await mcp.call_tool(
                "e2e_sandbox_probe",
                {"op": "create", "workspace_key": uniq("reach-refused"), "durability": "ephemeral"},
                raise_on_error=False,
            )
            assert refused.is_error, refused
            text = " ".join(getattr(part, "text", "") for part in refused.content)
            assert (
                "the network is not available: "
                f"{_ALLOW_SETTING}: {_PRIVATE_ENTRY} overlaps a private range; the egress tier never reaches one"
            ) in text
            assert _reached(stack, key, _ALLOWED_ADDRESS)
            assert not _reached(stack, key, _OTHER_PUBLIC)
            assert (await stack.api().get("/api/sandbox"))["egress_allow_list"] is True
        finally:
            await sandbox_probe_on(mcp, "destroy", session_id=session_id)
