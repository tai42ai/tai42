"""A run's faces of the sessions operations: every act a tool under its own name, ``send_session_input`` under
``session_input`` alone, each called as the run's acting principal — from a run at ``api:tools`` and from a session's
turn through its bridge, where a session opened, forked or moved to a version reaches no tool beyond the calling
session's own reach.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.keys import mint_owned
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_log import event, turn_tool_call
from tai42_e2e.session_setup import account, calling_session, close, opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import await_result, submit
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_kinds.names import FAKE_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def _version(api: Any, agent: str, tools: Any) -> None:
    """A new version of the template ``agent`` whose ``tools`` are those given."""
    body = {"kind": FAKE_KIND, "instructions": "Answer in one line.", "tools": tools}
    await api.post(f"/api/agents/{agent}/versions", json=body)


async def test_open_session_from_a_run_at_api_tools_opens_the_run_s_principal_s_session(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    user_id, owner = await account(sessions_stack, uniq)
    agent = await template(owner, uniq)
    # A member and their key run at ``api:tools`` through detached runs: the one-shot run is administrators' alone.
    view = await await_result(owner, await submit(owner, "open_session", {"agent": agent}))
    assert (view["owner"], view["key"], view["state"]) == (user_id, None, "opening")
    await event(owner, view["id"], "session.opened")
    await close(owner, view["id"])

    _, raw = await mint_owned(owner, uniq)
    keyed = sessions_stack.api().with_token(raw)
    from_the_key = await await_result(keyed, await submit(keyed, "open_session", {"agent": agent}))
    through_the_route = await keyed.post("/api/sessions", json={"agent": agent})
    assert from_the_key["owner"] == user_id
    assert from_the_key["key"] is not None
    assert from_the_key["key"] == through_the_route["key"]
    for session_id in (from_the_key["id"], through_the_route["id"]):
        await event(owner, session_id, "session.opened")
        await close(owner, session_id)


async def test_a_session_s_turn_opens_a_sibling_drives_it_and_closes_it_through_the_faces(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    calling = await calling_session(api, uniq, ["open_session", "session_input", "session_wait", "close_session"])
    sibling_agent = await template(api, uniq)

    opening = await turn_tool_call(api, calling, "open_session", agent=sibling_agent)
    assert opening["ok"] is True, opening
    sibling = opening["result"]
    owner = (await api.get(f"/api/sessions/{calling}"))["owner"]
    assert sibling["owner"] == owner
    await event(api, sibling["id"], "session.opened")

    sent = await turn_tool_call(api, calling, "session_input", session_id=sibling["id"], text="hi")
    assert sent["ok"] is True, sent
    assert set(sent["result"]) == {"input_id", "turn"}
    ended = await turn_tool_call(
        api, calling, "session_wait", session_id=sibling["id"], input_id=sent["result"]["input_id"]
    )
    assert ended["ok"] is True, ended
    assert ended["result"]["message"] == "echo: hi"

    closed = await turn_tool_call(api, calling, "close_session", session_id=sibling["id"], force=True)
    assert closed["ok"] is True, closed
    await close(api, calling)


async def test_a_session_s_turn_opens_siblings_counted_in_its_person_s_limit_refused_with_the_route_s_text(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    calling = await calling_session(api, uniq, ["open_session"])
    sibling_agent = await template(api, uniq)
    opened_ids = [calling]
    refused: dict[str, Any] | None = None
    for _ in range(10):
        opening = await turn_tool_call(api, calling, "open_session", agent=sibling_agent)
        if not opening["ok"]:
            refused = opening
            break
        opened_ids.append(opening["result"]["id"])
    assert refused is not None, "the person's open-sessions limit was never met"
    used = len(opened_ids)
    assert refused["error"] == f"you have {used} open sessions; the limit is {used}. Close one to open another."
    route = await api.request_raw("POST", "/api/sessions", json={"agent": sibling_agent})
    assert (route.status_code, route.json()["error"]) == (429, refused["error"])
    for session_id in reversed(opened_ids):
        await event(api, session_id, "session.opened")
        await close(api, session_id)


async def test_stop_session_from_a_run_ends_the_one_turn_it_names(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"hold": True}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "running"})
    await event(api, session_id, "turn.started")
    assert await await_result(api, await submit(api, "stop_session", {"session_id": session_id})) == {"turn": 1}
    ended = await event(api, session_id, "turn.ended")
    assert (ended["turn"], ended["data"]["stopped"]) == (1, True)
    await close(api, session_id)


async def test_a_session_s_turn_opens_a_template_within_its_reach_and_is_refused_one_beyond_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    reach = ["open_session", "session_wait"]
    calling = await calling_session(api, uniq, reach)
    beyond_name = await template(api, uniq, tools=["open_session", "close_session"])
    beyond_all = await template(api, uniq, tools="all-readable")
    for agent, refusal in (
        (beyond_name, f"agent {beyond_name} reaches tool close_session, which is not in the calling session's reach"),
        (beyond_all, f"agent {beyond_all} reaches all-readable, wider than the calling session's reach"),
    ):
        called = await turn_tool_call(api, calling, "open_session", agent=agent)
        assert (called["ok"], called["error"]) == (False, refusal)
    siblings = []
    for tools in (reach, ["open_session"], ["session_wa*"]):
        called = await turn_tool_call(api, calling, "open_session", agent=await template(api, uniq, tools=tools))
        assert called["ok"] is True, called
        siblings.append(called["result"]["id"])
    for session_id in (*siblings, calling):
        await event(api, session_id, "session.opened")
        await close(api, session_id)


async def test_a_session_s_turn_forks_a_sibling_within_its_reach_and_is_refused_one_beyond_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    calling = await calling_session(api, uniq, ["fork_session", "open_session"])
    within = await opened(api, await template(api, uniq, tools=["open_session"]))
    beyond_agent = await template(api, uniq, tools=["fork_session", "close_session"])
    beyond = await opened(api, beyond_agent)

    refused = await turn_tool_call(api, calling, "fork_session", session_id=beyond)
    assert (refused["ok"], refused["error"]) == (
        False,
        f"agent {beyond_agent} reaches tool close_session, which is not in the calling session's reach",
    )
    forked = await turn_tool_call(api, calling, "fork_session", session_id=within)
    assert forked["ok"] is True, forked
    assert forked["result"]["forked_from"]["session"] == within
    await event(api, forked["result"]["id"], "session.opened")
    for session_id in (forked["result"]["id"], within, beyond, calling):
        await close(api, session_id)


async def test_a_session_s_turn_moves_a_sibling_to_a_version_within_its_reach_and_is_refused_one_beyond_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    calling = await calling_session(api, uniq, ["move_session_version"])
    agent = await template(api, uniq, tools=["move_session_version"])
    await _version(api, agent, "all-readable")
    await _version(api, agent, [])
    sibling = await opened(api, agent, agent_version=1)

    refused = await turn_tool_call(api, calling, "move_session_version", session_id=sibling, version=2)
    assert (refused["ok"], refused["error"]) == (
        False,
        f"agent {agent} reaches all-readable, wider than the calling session's reach",
    )
    moved = await turn_tool_call(api, calling, "move_session_version", session_id=sibling, version=3)
    assert moved["ok"] is True, moved

    async def at_version_3() -> bool:
        return (await api.get(f"/api/sessions/{sibling}"))["agent_version"] == 3

    await wait_for_async(at_version_3, deadline=SESSION_DEADLINE, message="the sibling never moved to version 3")
    for session_id in (sibling, calling):
        await close(api, session_id)


async def test_send_session_input_is_listed_by_tools_list_as_session_input_alone(sessions_stack: TaiStack) -> None:
    async with sessions_stack.mcp(auth=sessions_stack.auth_token) as mcp:
        names = await mcp.tool_names()
    assert names.count("session_input") == 1
    assert "send_session_input" not in names
