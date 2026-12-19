"""The template family's session cases: a rename and a delete refused while sessions are open, the deployment default
``tools`` a template without its own takes on the next turn, the default agent file's two lines in the built workspace,
and a kind no plugin registers refused.
"""

from __future__ import annotations

from collections.abc import Callable
from fnmatch import fnmatchcase

import pytest

from tai42_e2e.httpapi import refusal_of
from tai42_e2e.session_files import session_file
from tai42_e2e.session_log import final_text
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def test_a_template_with_an_open_session_is_neither_renamed_nor_deleted(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq)
    renamed = uniq("assistant-renamed").replace("_", "-")
    session_id = await opened(api, agent)
    refusal = (409, f"agent {agent} has 1 open sessions")
    assert await refusal_of(api, "POST", f"/api/agents/{agent}/rename", json={"new_name": renamed}) == refusal
    assert await refusal_of(api, "DELETE", f"/api/agents/{agent}") == refusal
    await close(api, session_id)
    await state(api, session_id, "closed")
    await api.post(f"/api/agents/{agent}/rename", json={"new_name": renamed})
    await api.request("DELETE", f"/api/agents/{renamed}")


async def test_a_template_without_tools_reaches_the_deployment_default_on_its_turn(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    defaults = await api.get("/api/agent-defaults")
    session_id = await opened(api, await template(api, uniq, kind_settings={"list_reach": True}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "list"})
    await state(api, session_id, "idle")
    listed = [name for name in (await final_text(api, session_id, 1)).split(",") if name]
    assert all(any(fnmatchcase(name, pattern) for pattern in defaults["tools"]) for name in listed)
    await close(api, session_id)


async def test_the_default_agent_file_s_two_lines_are_in_the_built_workspace(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    instructions = (await api.get("/api/agent-defaults"))["instructions"]
    session_id = await opened(api, await template(api, uniq, instructions=instructions))
    first, second = (await session_file(api, session_id, "AGENTS.md")).decode().splitlines()[:2]
    assert first.startswith("Never write a secret into the workspace")
    assert second.startswith("When you need to know how this platform works")
    await close(api, session_id)


async def test_a_kind_no_plugin_registers_is_refused_at_create_and_at_a_new_version(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    absent = {"name": uniq("absent").replace("_", "-"), "kind": "absent-kind", "instructions": "x"}
    assert await refusal_of(api, "POST", "/api/agents", json=absent) == (400, "kind absent-kind is not registered")
    agent = await template(api, uniq)
    assert await refusal_of(
        api, "POST", f"/api/agents/{agent}/versions", json={"kind": "absent-kind", "instructions": "v2"}
    ) == (400, "kind absent-kind is not registered")
