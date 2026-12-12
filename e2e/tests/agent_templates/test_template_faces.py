"""A run's faces of the agents operations: a session's turn creates, versions and shares a template through its
bridge as its owner, the template private until the share, the person's templates limit met with the route's text, a
template's ``tools`` beyond the calling session's reach refused where a run that is no session creates it, and a face
the deployment's ``api_tools`` curation excludes is no tool: no template names it and no reach holds it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import refusal_of
from tai42_e2e.manifests.sessions import SESSIONS_EXCLUDED_FACE
from tai42_e2e.session_driving import close, input_reply, opened, person, person_key, template, turn_reply
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import run_now
from tai42_e2e_kinds.names import FAKE_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: The script that makes each turn call the tool its input names, with the arguments it names.
_INPUT_CALLS = {"input_calls": True}


def _body(name: str, tools: Any) -> dict[str, Any]:
    """A template body of the fake kind named ``name``, its ``tools`` those given."""
    return {"name": name, "kind": FAKE_KIND, "instructions": "Answer in one line.", "tools": tools}


async def _calling(api: Any, uniq: Callable[[str], str], tools: Any) -> str:
    """A session whose turns call the tool each input names, its template's ``tools`` those given; its id."""
    return await opened(api, await template(api, uniq, tools=tools, kind_settings=_INPUT_CALLS))


async def _called(api: Any, calling: str, tool: str, /, **arguments: Any) -> dict[str, Any]:
    """The bridge call of ``tool`` with ``arguments`` the session ``calling``'s next turn makes, as its engine reports
    it."""
    return json.loads(await input_reply(api, calling, json.dumps({"tool": tool, "arguments": arguments})))


def _name(uniq: Callable[[str], str]) -> str:
    return uniq("built").replace("_", "-")


async def test_a_session_s_turn_creates_versions_and_shares_a_template_its_owner_s_private_until_the_share(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = person_key(sessions_stack, uniq)
    api = owner.api(sessions_stack.base_url())
    other = person_key(sessions_stack, uniq)
    other_api = other.api(sessions_stack.base_url())
    calling = await _calling(api, uniq, ["create_agent", "save_agent_version", "share_agent", "get_agent"])
    name = _name(uniq)

    created = await _called(api, calling, "create_agent", **_body(name, ["get_agent"]))
    assert created["ok"] is True, created
    assert (await api.get(f"/api/agents/{name}"))["owner"] == owner.owner_id
    assert await refusal_of(other_api, "GET", f"/api/agents/{name}") == (
        404,
        f"agent {name} is not yours or does not exist",
    )

    versioned = await _called(api, calling, "save_agent_version", **_body(name, ["get_agent", "share_agent"]))
    assert versioned["ok"] is True, versioned
    assert (await api.get(f"/api/agents/{name}"))["version"] == 2

    shared = await _called(api, calling, "share_agent", name=name, share_with=[other.owner_id])
    assert shared["ok"] is True, shared
    assert (await other_api.get(f"/api/agents/{name}"))["name"] == name
    await close(api, calling)


async def test_the_templates_limit_is_met_from_a_session_s_turn_with_the_route_s_text(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    calling = await _calling(api, uniq, ["create_agent"])
    route_refusal: tuple[int, str] | None = None
    for _ in range(40):
        answer = await api.request_raw("POST", "/api/agents", json=_body(_name(uniq), []))
        if answer.status_code != 200:
            route_refusal = (answer.status_code, answer.json()["error"])
            break
    assert route_refusal is not None, "the person's templates limit was never met"
    assert route_refusal[0] == 429

    refused = await _called(api, calling, "create_agent", **_body(_name(uniq), []))
    assert (refused["ok"], refused["error"]) == (False, route_refusal[1])
    await close(api, calling)


async def test_a_template_beyond_the_calling_session_s_reach_is_refused_and_created_from_a_run_that_is_no_session(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    calling = await _calling(api, uniq, ["create_agent"])
    for tools, refusal in (
        (["create_agent", "get_agent"], "tool get_agent is not in the calling session's reach"),
        ("all-readable", "all-readable is wider than the calling session's reach"),
    ):
        name = _name(uniq)
        refused = await _called(api, calling, "create_agent", **_body(name, tools))
        assert (refused["ok"], refused["error"]) == (False, refusal)
        created = await run_now(api, "create_agent", **_body(name, tools))
        assert created["name"] == name
    await close(api, calling)


async def test_a_face_the_curation_excludes_is_named_by_no_template_and_reached_by_no_session(
    curated_faces_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(curated_faces_stack, uniq)
    assert await refusal_of(api, "POST", "/api/agents", json=_body(_name(uniq), [SESSIONS_EXCLUDED_FACE])) == (
        400,
        f"unknown tool {SESSIONS_EXCLUDED_FACE}",
    )
    session_id = await opened(api, await template(api, uniq, tools="all-readable", kind_settings={"list_reach": True}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "list"})
    reach = (await turn_reply(api, session_id)).split(",")
    assert "rename_agent" in reach
    assert SESSIONS_EXCLUDED_FACE not in reach
    await close(api, session_id)
