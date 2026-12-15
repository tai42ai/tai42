"""A route's state binding and catch-up on a session, each case on an agent- and on a session-targeted route.

The route is a poll-only api route of its owner's, run as the owner's key; its target config carries the binding. The
binding's state names no ``subject_expr``, so its record keys on the address's thread. Its injection prefixes the
turn's text with the record's ``last`` ("none" before any write); its update stores the turn's last own final as
``last``. The fake kind's template answers each input's text and, with ``show_unseen``, the thread lines it was
handed, so what reached the kind is read off its answer.

Cases: the injection handed to the kind's turn and the update applied once over the last own final; no update at a
turn that fails or is stopped; an update held for the reply's outcome applied once and read by the address's next
turn; the thread's lines — a refused message's line, a manual period's message and the operator's send — handed to
the address's next turn oldest first and once, and none to an input from the sessions door.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.route_reply_texts import UNSUPPORTED_TEXT
from tai42_e2e.session_driving import (
    SESSION_DEADLINE,
    api_route,
    event,
    events_named,
    input_reply,
    opened,
    person_key,
    route_message,
    route_opened_session,
    template,
    turn_reply,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e.state_records import declare_state, record_path, record_writes, wait_record, wait_subjects
from tai42_e2e.waiting import wait_for_async

pytestmark = pytest.mark.needs(
    "kind:versioning",
    "setting:agent-kind:e2e-fake-kind",
    "setting:conversations:redis",
    "setting:router:states",
    "store:redis",
)

_SHOW_UNSEEN = {"show_unseen": True}
_INJECTION_JQ = r'"\(.last // "none")|\($input.text)"'
_UPDATE_JQ = '[{op: "set", path: ["last"], value: .}]'
# The outcome mark: the reply's first announced delivery status, written as ``note`` under the attached template.
_MARK_JQ = '[{op: "set", path: ["note"], value: ($input.label + ":" + $input.status)}]'


@pytest.fixture(params=["agent", "session"])
def target_kind(request: pytest.FixtureRequest) -> str:
    """The route's target kind: every case holds on an agent- and on a session-targeted route."""
    return str(request.param)


def _owner(stack: TaiStack, uniq: Callable[[str], str]) -> tuple[str, ApiClient]:
    """An editor's key and its client: the route, its target config and its state are the key's, its turns run as it."""
    key = person_key(stack, uniq)
    return key.key_id, key.api(stack.base_url())


async def _routed(
    api: ApiClient,
    uniq: Callable[[str], str],
    runs_as: str,
    target_kind: str,
    *,
    kind_settings: dict[str, Any],
    binding: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """A route to a ``target_kind`` target of a fake-kind template scripted by ``kind_settings``, its target config
    carrying ``binding``; ``(route, target name)``. A session target is opened first, an agent target opens a session
    per address at its first message."""
    agent = await template(api, uniq, kind_settings=kind_settings)
    target = agent if target_kind == "agent" else await opened(api, agent)
    if binding is not None:
        await api.put(
            f"/api/conversation-configs/{target_kind}/{target}",
            json={"multichannel": False, "greeting_template": None, "state_binding": binding},
        )
    route = uniq("binding-route").replace("_", "-")
    await api_route(api, route, target_kind, target, runs_as)
    return route, target


async def _session_of(api: ApiClient, route: str, target_kind: str, target: str) -> str:
    """The session the route's turns run in: the target itself, or the one the agent target's route opened."""
    return target if target_kind == "session" else await route_opened_session(api, route)


def _thread_id(route: str, runs_as: str, user: str) -> str:
    """The api door's thread of ``user`` on ``route`` run as ``runs_as``."""
    return f"bridge:{route}:{quote(runs_as, safe='')}/{user}"


async def _last_binding(api: ApiClient, uniq: Callable[[str], str]) -> tuple[str, dict[str, Any]]:
    """A thread-keyed state and a binding that injects its ``last`` and updates it with the turn's value."""
    state_name = uniq("route_binding")
    await declare_state(api, state_name, "thread", {"last": {"type": "string"}})
    binding = {
        "states": [
            {
                "state": state_name,
                "input_injections": [{"jq": {"content": _INJECTION_JQ}, "into": "text"}],
                "updates": [{"jq": {"content": _UPDATE_JQ}}],
            }
        ]
    }
    return state_name, binding


async def _record_of(api: ApiClient, state_name: str) -> str:
    """The records door path of the one record of ``state_name``, keyed on the address's thread."""
    (subject,) = await wait_subjects(api, state_name, 1)
    assert subject["subject"]["kind"] == "thread"
    return record_path(state_name, subject["subject"])


async def _writes_of(api: ApiClient, state_name: str) -> int:
    """How many writes the ledgers of every record of ``state_name`` hold."""
    subjects = (await api.get(f"/api/states/{state_name}/subjects"))["subjects"]
    return sum([len(await record_writes(api, record_path(state_name, item["subject"]))) for item in subjects])


async def _finals(api: ApiClient, session_id: str, count: int) -> list[dict[str, Any]]:
    """The session's ``message.final`` events once ``count`` are logged."""
    await event(api, session_id, "message.final", count=count)
    return await events_named(api, session_id, "message.final")


async def test_the_injection_reaches_the_kind_and_the_update_applies_once_over_the_last_own_final(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = _owner(ownership_stack, uniq)
    state_name, binding = await _last_binding(api, uniq)
    route, target = await _routed(api, uniq, runs_as, target_kind, kind_settings={"replies": 2}, binding=binding)

    await route_message(api, route, uniq("bc-user"), "a", wait_seconds=0)

    session_id = await _session_of(api, route, target_kind, target)
    assert [final["data"]["text"] for final in await _finals(api, session_id, 2)] == [
        "echo: none|a (1/2)",
        "echo: none|a (2/2)",
    ]
    path = await _record_of(api, state_name)
    await wait_record(api, path, lambda record: record["data"].get("last") == "echo: none|a (2/2)", "no update")
    assert len(await record_writes(api, path)) == 1


@pytest.mark.parametrize("ending", ["fails", "stopped"])
async def test_a_turn_that_fails_or_is_stopped_applies_no_update(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str, ending: str
) -> None:
    runs_as, api = _owner(ownership_stack, uniq)
    state_name, binding = await _last_binding(api, uniq)
    kind_settings = {"malformed": "frameless"} if ending == "fails" else {"hold": True}
    route, target = await _routed(api, uniq, runs_as, target_kind, kind_settings=kind_settings, binding=binding)

    await route_message(api, route, uniq("bc-user"), "a", wait_seconds=0)
    session_id = await _session_of(api, route, target_kind, target)
    if ending == "stopped":
        await event(api, session_id, "turn.started")
        await api.post(f"/api/sessions/{session_id}/stop", json={})
    ended = await event(api, session_id, "turn.ended")

    assert ended["data"]["stopped"] is (ending == "stopped")
    assert await _writes_of(api, state_name) == 0


async def test_an_update_held_for_the_reply_s_outcome_applies_once_and_the_next_turn_reads_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = _owner(ownership_stack, uniq)
    state_name = uniq("route_outcome")
    mark = uniq("route-outcome-tpl").replace("_", "-")
    await declare_state(api, state_name, "thread", {"topic": {"type": "string"}})
    await api.put(
        f"/api/state-templates/{mark}",
        json={
            "kind": "state-template",
            "name": mark,
            "schema": {"type": "object", "properties": {"note": {"type": "string"}}},
            "template_jq": {
                "mark": {
                    "purpose": "update",
                    "params": ["label", "status"],
                    "writes": [["note"]],
                    "jq": {"content": _MARK_JQ},
                }
            },
        },
    )
    await api.put(f"/api/states/{state_name}/attachments/{mark}", json={"path": ["m"], "parameters": {}})
    binding = {
        "states": [
            {
                "state": state_name,
                "input_injections": [{"jq": {"content": r'"\(.m.note // "none")|\($input.text)"'}, "into": "text"}],
                "updates": [
                    {"template_jq": f"{mark}.mark", "adapter": {"content": '{label: "answered"}'}, "on": "outcome"}
                ],
            }
        ]
    }
    route, target = await _routed(api, uniq, runs_as, target_kind, kind_settings={}, binding=binding)
    user = uniq("bc-user")

    await route_message(api, route, user, "a", wait_seconds=0)
    session_id = await _session_of(api, route, target_kind, target)
    path = await _record_of(api, state_name)
    held = await wait_record(
        api, path, lambda record: str(record["data"].get("m", {}).get("note", "")).startswith("answered:"), "no mark"
    )
    note = held["data"]["m"]["note"]
    await route_message(api, route, user, "b", wait_seconds=0)

    assert await turn_reply(api, session_id, count=1) == "echo: none|a"
    assert await turn_reply(api, session_id, count=2) == f"echo: {note}|b"
    assert len(await _writes_reaching(api, path, 2)) == 2, "each turn's held update applies exactly once"


async def _writes_reaching(api: ApiClient, path: str, count: int) -> list[dict[str, Any]]:
    """The write-ledger rows of the record at ``path`` once ``count`` are there."""

    async def written() -> list[dict[str, Any]] | None:
        writes = await record_writes(api, path)
        return writes if len(writes) >= count else None

    return await wait_for_async(written, deadline=SESSION_DEADLINE, message=f"{path} never reached {count} writes")


async def test_the_thread_s_lines_reach_the_address_s_next_turn_oldest_first_and_once_and_none_another_door_s(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = _owner(ownership_stack, uniq)
    route, target = await _routed(api, uniq, runs_as, target_kind, kind_settings=_SHOW_UNSEEN)
    user = uniq("bc-user")
    thread_id = _thread_id(route, runs_as, user)

    await route_message(api, route, user, "a", wait_seconds=0)
    session_id = await _session_of(api, route, target_kind, target)
    assert await turn_reply(api, session_id, count=1) == "echo: a"
    # A message refused for its content is the route's failed turn of the address: its text and its line are owed.
    refused = await route_message(
        api,
        route,
        user,
        "a picture",
        wait_seconds=20,
        attachments=[{"kind": "image", "url": "https://example.com/p.png"}],
    )
    record = await api.get(f"/api/conversations/{route}/messages/{refused['message_id']}")
    assert (record["answer_status"], record["answer"]) == ("error", UNSUPPORTED_TEXT)
    # A manual period: its message reaches no turn and the operator answers it by hand.
    await api.put(f"/api/conversations/{route}/thread/mode", json={"thread_id": thread_id, "mode": "manual"})
    await route_message(api, route, user, "while manual", wait_seconds=0)
    await api.post(f"/api/conversations/{route}/thread/messages", json={"thread_id": thread_id, "text": "by hand"})
    await api.put(f"/api/conversations/{route}/thread/mode", json={"thread_id": thread_id, "mode": "agent"})

    # An input from the sessions door is handed no line of the thread.
    assert await input_reply(api, session_id, "from studio", deadline=SESSION_DEADLINE) == "echo: from studio"
    await route_message(api, route, user, "b", wait_seconds=0)
    handed = f"echo: b [user: a picture] [assistant: {UNSUPPORTED_TEXT}] [user: while manual] [assistant: by hand]"
    assert await turn_reply(api, session_id, count=3) == handed
    await route_message(api, route, user, "c", wait_seconds=0)
    assert await turn_reply(api, session_id, count=4) == "echo: c"
