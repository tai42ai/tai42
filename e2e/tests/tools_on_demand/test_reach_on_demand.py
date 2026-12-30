"""A session's tool reach on demand through the bridge: ``list``, ``search`` and ``describe``, a mounted entry's tools
under their ``<entry>__<tool>`` names, its change, and the closed vocabulary of a kind's events.

The fake kind's script reads the reach and answers it as its turn's text; a change of the reach
the next turn computes — a template's new version, or a grant its owner lost — is the session's
``tools.changed``.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests.manifest_mcp import served_tool_name
from tai42_e2e.manifests.sessions import SESSIONS_MOUNTED_MCP_TITLE
from tai42_e2e.seeding import seed_editor_principal
from tai42_e2e.session_log import event, events, events_named, final_text
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_kinds.engine import UNLISTED_EVENT
from tai42_e2e_kinds.names import FAKE_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind", "probe-tools")


async def test_list_search_and_describe_read_the_template_s_reach(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    listing = await template(api, uniq, tools=["e2e_echo", "e2e_fail*"], kind_settings={"list_reach": True})
    session_id = await opened(api, listing)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "list"})
    await state(api, session_id, "idle")
    listed = (await final_text(api, session_id, 1)).split(",")
    assert "e2e_echo" in listed
    assert all(name == "e2e_echo" or name.startswith("e2e_fail") for name in listed)
    await close(api, session_id)

    searching = await template(api, uniq, tools=["e2e_echo", "e2e_fail*"], kind_settings={"search_reach": "echo"})
    session_id = await opened(api, searching)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "search"})
    await state(api, session_id, "idle")
    assert (await final_text(api, session_id, 1)).split(",")[0] == "e2e_echo"
    await close(api, session_id)

    describing = await template(api, uniq, tools=["e2e_echo"], kind_settings={"describe_tool": "e2e_echo"})
    session_id = await opened(api, describing)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "describe"})
    await state(api, session_id, "idle")
    described = json.loads(await final_text(api, session_id, 1))
    assert described["name"] == "e2e_echo"
    assert "payload" in described["schema"]["properties"]
    await close(api, session_id)


async def test_a_mounted_entry_s_tools_are_named_entry_tool_in_the_reach_and_called_by_that_name(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    prefix = served_tool_name(SESSIONS_MOUNTED_MCP_TITLE, "")
    listing = await template(api, uniq, tools=[f"{prefix}*"], kind_settings={"list_reach": True})
    session_id = await opened(api, listing)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "list"})
    await state(api, session_id, "idle")
    listed = set((await final_text(api, session_id, 1)).split(","))
    assert {f"{prefix}ping", f"{prefix}echo", f"{prefix}reflect_env"} <= listed
    assert all(name.startswith(prefix) for name in listed)
    await close(api, session_id)

    script = {"call_tool": f"{prefix}echo", "call_arguments": {"payload": "mounted-call"}}
    session_id = await opened(api, await template(api, uniq, tools=[f"{prefix}echo"], kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "call"})
    await state(api, session_id, "idle")
    answered = json.loads(await final_text(api, session_id, 1))
    assert answered["ok"] is True
    assert "mounted-call" in json.dumps(answered["result"])
    (call,) = await events_named(api, session_id, "bridge.call")
    assert call["data"]["name"] == f"{prefix}echo"
    await close(api, session_id)


async def test_a_change_of_the_reach_is_seen_as_tools_changed_on_the_next_turn(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, tools=["e2e_echo"], kind_settings={"list_reach": True})
    session_id = await opened(api, agent)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await state(api, session_id, "idle")
    body = {"kind": FAKE_KIND, "instructions": "One line.", "tools": [], "kind_settings": {"list_reach": True}}
    await api.post(f"/api/agents/{agent}/versions", json=body)
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    await event(api, session_id, "session.agent_version")
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "two"})
    changed = await event(api, session_id, "tools.changed")
    assert changed["data"] == {"added": [], "removed": ["e2e_echo"]}
    assert changed["turn"] == 0
    await state(api, session_id, "idle")
    assert await final_text(api, session_id, 2) == ""
    await close(api, session_id)


async def _shared_preset(sharer: ApiClient, name: str, principal: str, reader: ApiClient) -> None:
    """A preset over ``e2e_echo`` ``sharer`` owns, shared with ``principal`` and in ``reader``'s reach."""
    await sharer.post(
        "/api/presets",
        json={
            "name": name,
            "base_tool": "e2e_echo",
            "description": "echo of a text",
            "input_schema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
            "input_map": "{payload: .text}",
        },
    )
    await sharer.post(f"/api/presets/{name}/share", json={"with": [principal]})

    async def readable() -> bool | None:
        return True if name in [preset["name"] for preset in await reader.get("/api/presets")] else None

    await wait_for_async(readable, deadline=30.0, message=f"preset {name} never reached {principal}")


async def test_a_grant_the_owner_lost_is_seen_as_tools_changed_on_the_next_turn(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner_id = uniq("reach-owner").replace("_", "-")
    owner = seed_editor_principal(
        sessions_stack.infra, sessions_stack.resources, owner_id=owner_id, key_id=f"{owner_id}-key"
    ).api(sessions_stack.base_url())
    sharer = person(sessions_stack, uniq)
    preset = uniq("granted_echo")
    await _shared_preset(sharer, preset, owner_id, owner)
    session_id = await opened(owner, await template(owner, uniq, tools=[preset], kind_settings={"list_reach": True}))
    await owner.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await state(owner, session_id, "idle")
    assert await final_text(owner, session_id, 1) == preset
    await sharer.post(f"/api/presets/{preset}/unshare", json={})
    await owner.post(f"/api/sessions/{session_id}/input", json={"text": "two"})
    changed = await event(owner, session_id, "tools.changed")
    assert (changed["turn"], changed["data"]) == (0, {"added": [], "removed": [preset]})
    await state(owner, session_id, "idle")
    assert await final_text(owner, session_id, 2) == ""
    await close(owner, session_id)


async def test_a_kind_event_outside_the_vocabulary_fails_the_turn_with_its_error(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"malformed": "unlisted"}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await event(api, session_id, "turn.ended")
    logged = await events(api, session_id)
    (refused,) = [frame for frame in logged if frame["event"] == "error"]
    assert (refused["turn"], refused["data"]) == (
        1,
        {
            "code": "event_refused",
            "message": f"kind {FAKE_KIND} emitted {UNLISTED_EVENT}, which is not in the vocabulary",
            "fails_turn": True,
        },
    )
    assert "message.final" not in [frame["event"] for frame in logged]
    await close(api, session_id)
