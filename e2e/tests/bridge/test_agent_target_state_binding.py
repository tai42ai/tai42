"""A conversation route onto a session, its target config carrying a state binding, on the fake kind.

The binding attaches a state with no ``subject_expr``, so the record lands under the address's thread. Its injection
writes the session's input ``text`` from the record before the turn; its update writes the turn's answer (``.``) back
to the record after it. The template's script shows the thread lines the session was handed, so a line it neither
produced nor received — an operator's send on the thread — reaches its next turn once.

Legs: a route whose ``agent`` target opens a session per address, over two turns with an operator's send between them;
and a route naming a session of its owner.
"""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import quote

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import SESSION_DEADLINE, api_route, route_message, state, template
from tai42_e2e.state_records import declare_state, record_path, record_writes, wait_record, wait_subjects

from ._bridge_support import BridgeHarness

pytestmark = pytest.mark.needs(
    "kind:identity",
    "setting:agent-kind:e2e-fake-kind",
    "setting:conversations",
    "setting:router:states",
    "setting:seeded-access-control",
    "store:redis",
)

_SHOW_UNSEEN = {"show_unseen": True}
# The injection prefixes the turn's text with the record's ``last`` ("none" before any write); the update stores the
# turn's answer as ``last``.
_INJECTION_JQ = r'"\(.last // "none")|\($input.text)"'
_UPDATE_JQ = '[{op: "set", path: ["last"], value: .}]'


def _binding(state_name: str) -> dict[str, object]:
    return {
        "states": [
            {
                "state": state_name,
                "input_injections": [{"jq": {"content": _INJECTION_JQ}, "into": "text"}],
                "updates": [{"jq": {"content": _UPDATE_JQ}}],
            }
        ]
    }


async def _owner(bridge: BridgeHarness, uniq: Callable[[str], str], tag: str) -> tuple[str, ApiClient]:
    """A key of its own and its client: the route runs as it and the session is its."""
    runs_as = uniq(f"{tag}-exec")
    return runs_as, bridge.api(token=await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"]))


async def _bound(api: ApiClient, uniq: Callable[[str], str], kind: str, name: str) -> str:
    """Declare a thread-keyed state and bind it, as the target's owner, on the target ``(kind, name)``; its name."""
    state_name = uniq(f"{kind}_binding_status")
    await declare_state(api, state_name, "thread", {"last": {"type": "string"}})
    await api.put(
        f"/api/conversation-configs/{kind}/{name}",
        json={"multichannel": False, "greeting_template": None, "state_binding": _binding(state_name)},
    )
    saved = await api.get(f"/api/conversation-configs/{kind}/{name}")
    assert saved["state_binding"]["states"][0]["state"] == state_name
    return state_name


async def _record_path(api: ApiClient, state_name: str) -> str:
    subject = (await wait_subjects(api, state_name, 1))[0]["subject"]
    # The binding named no subject: the record keys on the address's thread.
    assert subject["kind"] == "thread"
    return record_path(state_name, subject)


async def _last_is(api: ApiClient, path: str, value: str, turn: str) -> None:
    await wait_record(api, path, lambda record: record["data"].get("last") == value, f"{turn}'s update never landed")


async def test_an_agent_route_s_session_turns_inject_update_and_are_handed_an_operator_s_line_once(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    runs_as, api = await _owner(bridge, uniq, "sb-agent")
    agent = await template(api, uniq, kind_settings=_SHOW_UNSEEN)
    state_name = await _bound(api, uniq, "agent", agent)
    route = uniq("sb-route").replace("_", "-")
    await api_route(api, route, "agent", agent, runs_as)
    user = uniq("sb-user")

    # Turn 1: no record yet, so the injection prefixes "none"; the update stores the session's answer.
    await route_message(api, route, user, "a", wait_seconds=0)
    path = await _record_path(api, state_name)
    first = "echo: none|a"
    await _last_is(api, path, first, "turn 1")

    # An operator's line on the thread is the one line the session neither produced nor received.
    thread_id = f"bridge:{route}:{quote(runs_as, safe='')}/{user}"
    await bridge.api().post(
        f"/api/conversations/{route}/thread/messages", json={"thread_id": thread_id, "text": "from the operator"}
    )

    # Turn 2: the injection reads turn 1's update; the session is handed the operator's line.
    await route_message(api, route, user, "b", wait_seconds=0)
    second = f"echo: {first}|b [assistant: from the operator]"
    await _last_is(api, path, second, "turn 2")

    # Turn 3: the operator's line was handed once.
    await route_message(api, route, user, "c", wait_seconds=0)
    await _last_is(api, path, f"echo: {second}|c", "turn 3")
    assert len(await record_writes(api, path)) == 3, "each turn applies its binding's updates exactly once"


async def test_a_session_route_s_turn_injects_and_updates_through_the_session_s_binding(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    runs_as, api = await _owner(bridge, uniq, "sb-session")
    agent = await template(api, uniq)
    session = await api.post("/api/sessions", json={"agent": agent})
    await state(api, session["id"], "idle", deadline=SESSION_DEADLINE)
    state_name = await _bound(api, uniq, "session", session["id"])
    route = uniq("sb-session-route").replace("_", "-")
    await api_route(api, route, "session", session["id"], runs_as)

    await route_message(api, route, uniq("sb-user"), "x", wait_seconds=0)

    path = await _record_path(api, state_name)
    await _last_is(api, path, "echo: none|x", "the turn")
    assert len(await record_writes(api, path)) == 1
