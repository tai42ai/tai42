"""A route's state binding and catch-up on a session, each case on an agent- and on a session-targeted route.

The route is a poll-only api route of its owner's, or a route on the recording channel, run as the owner's key; its
target config carries the binding. The binding's state names no ``subject_expr``, so its record keys on the address's
thread. Its injection prefixes the turn's text with the record's ``last`` ("none" before any write); its update stores
the turn's last own final as ``last``. An update held for the reply's outcome writes ``answered:<status>``, the status
the reply first landed on, as the record's mark, which the injection prefixes the next turn's text with instead. The
fake kind's template answers each input's text and, with ``show_unseen``, the thread lines it was handed, so what
reached the kind is read off its answer.

Cases: the injection handed to the kind's turn and the update applied once over the last own final, by the holder that
ends the turn where the one that started it is lost; no update at a turn that fails or is stopped; an update held for
the reply's outcome applied once — with the reply's own status and never the message's ``silent``, with the first
reply's status where the turn sent several, with ``failed`` where the reply failed, at its landing where the reply lands
after the turn's end, and by the next holder where the one that held it is lost —, dropped where the turn ends clean
with no text or its route is deleted before its reply, and read by the address's next turn; the thread's lines — a
refused message's line, a manual period's message and the operator's send — handed to the address's next turn oldest
first and once, and none to an input from the sessions door.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.channel_recordings import (
    channel_acts,
    post_channel_message,
    recording_route,
    recording_route_body,
    wait_channel_acts,
)
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.route_reply_texts import UNSUPPORTED_TEXT
from tai42_e2e.session_driving import (
    SESSION_DEADLINE,
    TAKE_OVER_DEADLINE,
    api_route,
    event,
    events_named,
    input_reply,
    respawn_after_the_engine_ended_it,
    route_message,
    turn_reply,
)
from tai42_e2e.session_holds import held_call_script, release_held_call, wait_for_held_call
from tai42_e2e.session_route_targets import api_thread_id, route_owner, route_session, session_target
from tai42_e2e.stack import TaiStack
from tai42_e2e.state_records import declare_state, record_path, record_writes, wait_record, wait_subjects
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.recording_channel_names import (
    OUTWAITS_FIRST_NOTICE_MARK,
    RECORDING_CHANNEL,
    REFUSES_NOTICES_MARK,
)

pytestmark = pytest.mark.needs(
    "kind:channels:recording",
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


async def _routed(
    api: ApiClient,
    uniq: Callable[[str], str],
    runs_as: str,
    target_kind: str,
    *,
    kind_settings: dict[str, Any],
    binding: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """A poll-only api route to a :func:`session_target`; ``(route, target name)``."""
    target = await session_target(api, uniq, target_kind, kind_settings=kind_settings, binding=binding)
    route = uniq("binding-route").replace("_", "-")
    await api_route(api, route, target_kind, target, runs_as)
    return route, target


@asynccontextmanager
async def _channel_routed(
    api: ApiClient,
    uniq: Callable[[str], str],
    runs_as: str,
    target_kind: str,
    *,
    kind_settings: dict[str, Any],
    binding: dict[str, Any],
) -> AsyncIterator[tuple[str, str, str]]:
    """A route on the recording channel to a :func:`session_target`, deleted on exit; ``(route, target name,
    identity)``."""
    target = await session_target(api, uniq, target_kind, kind_settings=kind_settings, binding=binding)
    identity = uniq("binding-line")
    name = uniq("binding-channel-route").replace("_", "-")
    async with recording_route(
        api,
        name,
        channel=RECORDING_CHANNEL,
        our_identity=identity,
        target_kind=target_kind,
        target_name=target,
        runs_as=runs_as,
    ) as route:
        yield route, target, identity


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
    runs_as, api = route_owner(ownership_stack, uniq)
    state_name, binding = await _last_binding(api, uniq)
    route, target = await _routed(api, uniq, runs_as, target_kind, kind_settings={"replies": 2}, binding=binding)

    await route_message(api, route, uniq("bc-user"), "a", wait_seconds=0)

    session_id = await route_session(api, route, target_kind, target)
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
    runs_as, api = route_owner(ownership_stack, uniq)
    state_name, binding = await _last_binding(api, uniq)
    kind_settings = {"malformed": "frameless"} if ending == "fails" else {"hold": True}
    route, target = await _routed(api, uniq, runs_as, target_kind, kind_settings=kind_settings, binding=binding)

    await route_message(api, route, uniq("bc-user"), "a", wait_seconds=0)
    session_id = await route_session(api, route, target_kind, target)
    if ending == "stopped":
        await event(api, session_id, "turn.started")
        await api.post(f"/api/sessions/{session_id}/stop", json={})
    ended = await event(api, session_id, "turn.ended")

    assert ended["data"]["stopped"] is (ending == "stopped")
    assert await _writes_of(api, state_name) == 0


async def _mark_binding(api: ApiClient, uniq: Callable[[str], str]) -> tuple[str, dict[str, Any]]:
    """A thread-keyed state whose attached template marks ``answered:<status>``, and a binding that injects the mark
    and holds the mark for the reply's outcome."""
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
    return state_name, binding


async def _marked(api: ApiClient, state_name: str, note: str) -> str:
    """The records door path of the state's one record, once its mark reads ``note``; the mark is written once."""
    path = await _record_of(api, state_name)
    await wait_record(api, path, lambda record: record["data"].get("m", {}).get("note") == note, f"no mark {note!r}")
    assert len(await record_writes(api, path)) == 1, "the held update applies exactly once"
    return path


async def _held_saves(stack: TaiStack, state_name: str) -> list[str]:
    """The statuses of the outstanding saves that write ``state_name``."""
    page = await stack.api().get("/api/state-pending-saves")
    return [item["status"] for item in page["items"] if state_name in item["states"]]


async def test_an_update_held_for_the_reply_s_outcome_applies_once_with_its_status_and_the_next_turn_reads_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    state_name, binding = await _mark_binding(api, uniq)
    route, target = await _routed(api, uniq, runs_as, target_kind, kind_settings={}, binding=binding)
    user = uniq("bc-user")

    await route_message(api, route, user, "a", wait_seconds=0)
    session_id = await route_session(api, route, target_kind, target)
    # A poll-only route's reply lands ``delivered`` at once; the message's own record lands ``silent``, never applied.
    await _marked(api, state_name, "answered:delivered")
    await route_message(api, route, user, "b", wait_seconds=0)

    assert await turn_reply(api, session_id, count=1) == "echo: none|a"
    assert await turn_reply(api, session_id, count=2) == "echo: answered:delivered|b"


async def _writes_reaching(api: ApiClient, path: str, count: int) -> list[dict[str, Any]]:
    """The write-ledger rows of the record at ``path`` once ``count`` are there."""

    async def written() -> list[dict[str, Any]] | None:
        writes = await record_writes(api, path)
        return writes if len(writes) >= count else None

    return await wait_for_async(written, deadline=SESSION_DEADLINE, message=f"{path} never reached {count} writes")


async def test_the_thread_s_lines_reach_the_address_s_next_turn_oldest_first_and_once_and_none_another_door_s(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    route, target = await _routed(api, uniq, runs_as, target_kind, kind_settings=_SHOW_UNSEEN)
    user = uniq("bc-user")
    thread_id = api_thread_id(route, runs_as, user)

    await route_message(api, route, user, "a", wait_seconds=0)
    session_id = await route_session(api, route, target_kind, target)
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


async def _texts(api: ApiClient, session_id: str, turn: int) -> list[str]:
    """The texts of turn ``turn``'s finals, once the turn ended."""
    await event(api, session_id, "turn.ended", count=turn, deadline=TAKE_OVER_DEADLINE)
    return [
        final["data"]["text"] for final in await events_named(api, session_id, "message.final") if final["turn"] == turn
    ]


@pytest.mark.parametrize(
    ("replies", "sender_mark", "status"),
    [
        pytest.param(2, "", "provisional", id="several-replies"),
        pytest.param(1, REFUSES_NOTICES_MARK, "failed", id="failed-reply"),
    ],
)
async def test_an_update_held_for_the_reply_s_outcome_applies_with_the_first_reply_s_status(
    ownership_stack: TaiStack,
    uniq: Callable[[str], str],
    target_kind: str,
    replies: int,
    sender_mark: str,
    status: str,
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    state_name, binding = await _mark_binding(api, uniq)
    sender = f"{uniq('bc-sender')}-{sender_mark}"
    async with _channel_routed(
        api, uniq, runs_as, target_kind, kind_settings={"replies": replies}, binding=binding
    ) as (route, target, identity):
        await post_channel_message(
            ownership_stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="a"
        )
        session_id = await route_session(api, route, target_kind, target)
        sent = await wait_channel_acts(ownership_stack, sender, "notify", count=replies)
        await _marked(api, state_name, f"answered:{status}")
        await post_channel_message(
            ownership_stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="b"
        )

        first = await _texts(api, session_id, 1)
        assert len(first) == replies
        assert [act["message"] for act in sent][:replies] == first
        assert {act["refused"] for act in sent} == {bool(sender_mark)}
        assert await _texts(api, session_id, 2) == [text.replace("none|a", f"answered:{status}|b") for text in first]


async def _swept_until_noticed(stack: TaiStack, recipient: str, count: int) -> list[dict[str, Any]]:
    """The notices recorded for ``recipient`` once ``count`` are, one stalled-delivery sweep pass run in the worker
    before each look: a pass re-drives a reply only once its delivery claim lapsed."""
    async with stack.mcp(auth=stack.auth_token) as mcp:

        async def noticed() -> list[dict[str, Any]] | None:
            swept = await mcp.call_tool("e2e_sweep_stalled_deliveries", {})
            assert swept.data["swept"] is True, swept.data
            acts = channel_acts(stack, recipient, "notify")
            return acts if len(acts) >= count else None

        return await wait_for_async(
            noticed, deadline=SESSION_DEADLINE, interval=1.0, message=f"fewer than {count} notices to {recipient}"
        )


@pytest.mark.needs("probe-tools", "setting:CONVERSATIONS_DELIVERY_SEND_TIMEOUT_SECONDS=3")
async def test_an_update_held_for_the_reply_s_outcome_applies_at_its_landing_where_the_reply_lands_after_the_turn_s_end(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    state_name, binding = await _mark_binding(api, uniq)
    sender = f"{uniq('bc-sender')}-{OUTWAITS_FIRST_NOTICE_MARK}"
    async with _channel_routed(api, uniq, runs_as, target_kind, kind_settings={}, binding=binding) as (
        route,
        target,
        identity,
    ):
        await post_channel_message(
            ownership_stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="a"
        )
        session_id = await route_session(api, route, target_kind, target)
        ended = await event(api, session_id, "turn.ended")
        (final,) = await events_named(api, session_id, "message.final")
        reply_path = f"/api/conversations/{route}/messages/session-{session_id}-{final['seq']}"
        # The writes are read first and the reply's status last: a status still pending at the last read was pending
        # at every read before it. The worker's own sweep may re-drive the reply once its claim lapses, so a status
        # that landed meanwhile proves nothing of the moment before the landing.
        writes = await _writes_of(api, state_name)
        held = await _held_saves(ownership_stack, state_name)
        noticed = len(channel_acts(ownership_stack, sender, "notify"))
        status = (await api.get(reply_path))["delivery_status"]
        notices = await _swept_until_noticed(ownership_stack, sender, 2)
        await _marked(api, state_name, "answered:provisional")
        landed = (await api.get(reply_path))["delivery_status"]
        await post_channel_message(
            ownership_stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="b"
        )

        assert ended["data"]["stopped"] is False
        if status == "pending_delivery":
            # A re-drive's notice is recorded before its status lands: the first notice went out by then at least.
            assert noticed >= 1
            assert (len(held), writes) == (1, 0)
            assert set(held) <= {"awaiting_outcome", "parked"}
        else:
            assert status == "provisional"
        assert [notice["message"] for notice in notices] == ["echo: none|a", "echo: none|a"]
        assert landed == "provisional"
        assert await _texts(api, session_id, 2) == ["echo: answered:provisional|b"]


async def test_an_update_held_for_the_reply_s_outcome_applies_once_under_the_next_holder_where_its_holder_is_lost(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    state_name, binding = await _mark_binding(api, uniq)
    sender = uniq("bc-sender")
    script = {"lose_worker_at": "message.final"}
    async with _channel_routed(api, uniq, runs_as, target_kind, kind_settings=script, binding=binding) as (
        route,
        target,
        identity,
    ):
        await post_channel_message(
            ownership_stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="a"
        )
        respawn_after_the_engine_ended_it(ownership_stack)
        session_id = await route_session(api, route, target_kind, target)
        assert await _texts(api, session_id, 1) == ["echo: none|a"]
        await _marked(api, state_name, "answered:provisional")
        await post_channel_message(
            ownership_stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="b"
        )

        assert await _texts(api, session_id, 2) == ["echo: answered:provisional|b"]


async def test_an_update_with_no_op_id_applies_once_where_the_holder_is_lost_before_the_turn_s_end(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    state_name, binding = await _last_binding(api, uniq)
    script = {"lose_worker_at": "message.final"}
    route, target = await _routed(api, uniq, runs_as, target_kind, kind_settings=script, binding=binding)
    user = uniq("bc-user")

    await route_message(api, route, user, "a", wait_seconds=0)
    respawn_after_the_engine_ended_it(ownership_stack)
    session_id = await route_session(api, route, target_kind, target)
    assert await _texts(api, session_id, 1) == ["echo: none|a"]
    path = await _record_of(api, state_name)
    await wait_record(api, path, lambda record: record["data"].get("last") == "echo: none|a", "no update")
    await route_message(api, route, user, "b", wait_seconds=0)

    assert await _texts(api, session_id, 2) == ["echo: echo: none|a|b"]
    assert len(await record_writes(api, path)) == 2, "the lost holder's update applied once, by the holder that ended"


async def test_an_update_held_for_the_reply_s_outcome_is_dropped_where_the_turn_ends_clean_with_no_text(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    state_name, binding = await _mark_binding(api, uniq)
    sender = uniq("bc-sender")
    no_text_first = {"replies_by_turn": [0]}
    async with _channel_routed(api, uniq, runs_as, target_kind, kind_settings=no_text_first, binding=binding) as (
        route,
        target,
        identity,
    ):
        await post_channel_message(
            ownership_stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="a"
        )
        session_id = await route_session(api, route, target_kind, target)
        ended = await event(api, session_id, "turn.ended")
        await wait_channel_acts(ownership_stack, sender, "notify")
        dropped = (await _writes_of(api, state_name), await _held_saves(ownership_stack, state_name))
        await post_channel_message(
            ownership_stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="b"
        )
        second = await turn_reply(api, session_id, count=2)

        assert ended["data"]["stopped"] is False
        assert dropped == (0, [])
        assert second == "echo: none|b"


async def test_an_update_held_for_the_reply_s_outcome_is_dropped_where_the_route_is_deleted_before_its_reply(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str, tmp_path: Path
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    state_name, binding = await _mark_binding(api, uniq)
    sender = uniq("bc-sender")
    script = held_call_script(tmp_path, "turn")
    async with _channel_routed(api, uniq, runs_as, target_kind, kind_settings=script, binding=binding) as (
        route,
        target,
        identity,
    ):
        await post_channel_message(
            ownership_stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="a"
        )
        session_id = await route_session(api, route, target_kind, target)
        wait_for_held_call(tmp_path, "turn")
        await api.delete(f"/api/conversations/{route}")
        release_held_call(tmp_path)
        ended = await event(api, session_id, "turn.ended")
        dropped = (await _writes_of(api, state_name), await _held_saves(ownership_stack, state_name))
        # The route back under its name and identity: the address's next turn reads what the first one left.
        body = recording_route_body(
            channel=RECORDING_CHANNEL,
            our_identity=identity,
            target_kind=target_kind,
            target_name=target,
            runs_as=runs_as,
        )
        await api.post(f"/api/conversations/{route}", json=body)
        await post_channel_message(
            ownership_stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="b"
        )

        assert ended["data"]["stopped"] is False
        assert await _texts(api, session_id, 1) == ["echo: none|a"]
        assert dropped == (0, [])
        assert await _texts(api, session_id, 2) == ["echo: none|b"]
