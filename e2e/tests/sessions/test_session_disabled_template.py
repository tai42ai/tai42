"""A session over a template an administrator disables: a move onto it refused, a session open before it running on.

Over ``ownership_stack`` (the sessions family beside the administrator's acts):

- a version move onto the disabled template is refused at the route ``409 agent <name> is disabled``, and one
  written before the disable is not applied at the holder — ``error {agent_version_refused}`` with the same text,
  the session on its version;
- a session opened from the template before its disable takes inputs and runs turns.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.session_driving import event, input_reply, opened, person, state, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing
from tai42_e2e_kinds.names import FAKE_KIND

pytestmark = pytest.mark.needs(
    "kind:versioning", "kind:identity", "setting:agent-kind:e2e-fake-kind", "setting:seeded-access-control"
)

#: The template kind's key on the administrator's door.
_AGENTS = "agents"


async def test_a_move_onto_a_disabled_template_is_refused_at_the_route_and_at_the_holder(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    api = person(stack, uniq)
    agent = await template(api, uniq, kind_settings={"hold": True})
    session = await opened(api, agent)
    await api.post(f"/api/agents/{agent}/versions", json={"kind": FAKE_KIND, "instructions": "v2"})
    await api.post(f"/api/sessions/{session}/input", json={"text": "hold"})
    await event(api, session, "turn.started")
    await api.post(f"/api/sessions/{session}/agent-version", json={})

    await act_on_team_thing(root, _AGENTS, agent, "disable")
    await api.post(f"/api/sessions/{session}/stop", json={})

    refused = await event(api, session, "error")
    assert refused["data"] == {"code": "agent_version_refused", "message": f"agent {agent} is disabled"}, refused
    assert (await state(api, session, "idle"))["agent_version"] == 1
    refusal = await api.post(f"/api/sessions/{session}/agent-version", json={}, expect=409)
    assert refusal["error"] == f"agent {agent} is disabled", refusal


async def test_a_session_open_before_its_template_was_disabled_takes_inputs_and_runs_turns(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    api = person(stack, uniq)
    agent = await template(api, uniq)
    session = await opened(api, agent)

    await act_on_team_thing(stack.api(), _AGENTS, agent, "disable")

    refused = await api.post("/api/sessions", json={"agent": agent}, expect=409)
    assert refused["error"] == f"agent {agent} is disabled", refused
    assert await input_reply(api, session, "still here") == "echo: still here"
