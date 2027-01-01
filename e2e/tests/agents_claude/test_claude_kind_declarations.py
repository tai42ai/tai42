"""What the ``claude_code`` kind declares, at the doors that read it: its row in the kinds listing, over HTTP and the
CLI; the sessions it gives no state lifetime; and the disks its sessions leave the platform to remove."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.index_pages import listed_rows
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import run_tai
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING, home_disk, workspace_disk

from ._claude_support import CLAUDE_CODE, SCRIPTED_LEG, claude_session, signed_in

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code"),
    SCRIPTED_LEG,
]


async def test_the_kind_is_listed_with_what_it_declares_over_http_and_the_cli(
    claude_agent_stack: TaiStack, tmp_path: Path
) -> None:
    stack = claude_agent_stack
    row = (await listed_rows(stack.api(), "/api/agent-kinds"))[CLAUDE_CODE]
    schema = row.pop("kind_settings_schema")
    assert row == {
        "name": CLAUDE_CODE,
        "description": (
            "Run Claude Code inside a session: the real claude binary over the Agent SDK, with the platform's tools, "
            "your skills, commands and subagents."
        ),
        "capabilities": {"images": True, "structured_output": True, "custom_image": True},
        "skills_path": ".claude/skills",
        "signin_connector": CLAUDE_CODE,
    }
    assert {"permission_mode", "slash_commands", "mcp_servers", "settings"} <= set(schema["properties"])

    listed = run_tai(stack.origin(stack.port_a), str(stack.auth_token), tmp_path, "agents", "kinds")
    assert listed.returncode == 0, listed.stderr
    (shown,) = [item for item in json.loads(listed.stdout)["items"] if item["name"] == CLAUDE_CODE]
    assert shown == {**row, "kind_settings_schema": schema}


@pytest.mark.needs("files")
async def test_a_session_ends_at_its_own_lifetime_and_its_close_removes_both_disks(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    session_id = await claude_session(api, uniq)
    detail = await api.get(f"/api/sessions/{session_id}")
    assert (detail["kind_state_until"], detail["expiry_cause"]) == (None, "lifetime")
    root = stack.config.env[ROOT_SETTING]
    disks = [Path(workspace_disk(root, session_id)), Path(home_disk(root, session_id))]
    assert [disk.is_dir() for disk in disks] == [True, True]
    await close(api, session_id)
    await state(api, session_id, "closed")
    assert [disk.exists() for disk in disks] == [False, False]
