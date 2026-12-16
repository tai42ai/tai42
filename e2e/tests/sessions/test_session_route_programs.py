"""A route's start and reply programs on a session's turn, and the files a turn is handed, each case on an agent- and on
a session-targeted route.

The route is a poll-only api route of its owner's, run as the owner's key. The fake kind's template answers each
input's text, its files' paths in the turn's inbox and, with ``show_unseen``, the thread lines it was handed with their
files, so what reached the kind is read off its answer. A file is a document the owner uploaded through the media
door: the fake kind reads no image.

Cases: a start program reading ``turn.lines``, the reply window and the message's ``params`` and building the whole
input — its text, a file of the owner's and the lines it keeps —, the kind handed exactly those, a line it left out
handed neither then nor later, and the binding's injection reading what it built; one building null dropping the input
``no input``, no turn and nothing sent, its message a line of the next turn; one failing, the turn's
``start_program_failed`` and the sender answered with the route's ``error`` text; a reply program building each
final's text, its null sending silence that names no turn, its failure that reply's ``error`` text and the turn going
on, and an engine-originated turn's final built by it; each of ``cancel_expr``, ``resume_expr`` and ``extras_expr``
refused at the write; a missed line's file placed in the turn's inbox and handed with the line; and a route that
gathers a text and then a file inside its window into one turn with both, in order, in the default input and in the
start program's payload.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from tai42_contract.conversations import NON_TOOL_TARGET_NOUNS

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.route_reply_texts import ERROR_ANSWER_TEXT
from tai42_e2e.session_driving import (
    api_route,
    engine_turn_final,
    event,
    events_named,
    input_ids,
    route_message,
    route_opened_session,
    route_reply,
    template,
    turn_reply,
    uploaded_media,
)
from tai42_e2e.session_route_targets import (
    api_thread_id,
    operator_sends,
    route_owner,
    route_session,
    served_attachment,
    session_target,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e.state_records import declare_state

pytestmark = pytest.mark.needs(
    "kind:versioning",
    "setting:agent-kind:e2e-fake-kind",
    "setting:conversations:redis",
    "setting:router:states",
    "store:redis",
)

_SHOW_UNSEEN = {"show_unseen": True}
_NOTES = b"plain notes for the turn\n"

# The whole input from the payload: the reply window's state before the text, the file the message's params name, and
# every line but the one the program leaves out.
_BUILDS_THE_INPUT = (
    r'{text: "\(.turn.reply_window.state): \(.message)", attachments: [.params.file // empty], '
    r'unseen: [.turn.lines[] | select(.content != "left out")]}'
)
# The binding's injection reads the input the program built: how many lines it kept, then its text.
_READS_THE_BUILT_INPUT = r'"\($input.unseen | length) kept|\($input.text)"'
# The message ``skip`` builds no input; every other one is its text and the lines it is owed.
_SKIPS = 'if .message == "skip" then null else {text: .message, unseen: .turn.lines} end'
# The message ``boom`` fails the program; every other one is its text, its files and the lines it is owed.
_FAILS_ON_BOOM = (
    'if .message == "boom" then error("no input for boom") '
    "else {text: .message, attachments: [.attachments[]?.url], unseen: .turn.lines} end"
)
# A final naming ``quiet`` is silence, one naming ``bad`` fails the program, every other one is said back.
_REPLIES = (
    'if (.text | test("quiet")) then null elif (.text | test("bad")) then error("no reply for bad") '
    'else "said: " + .text end'
)
# The gathered turn's texts joined by ``+`` and its files in order.
_GATHERS = '{text: (.messages | map(.text) | join("+")), attachments: [.attachments[].url]}'


async def _routed(
    api: ApiClient,
    uniq: Callable[[str], str],
    runs_as: str,
    target_kind: str,
    *,
    kind_settings: dict[str, Any],
    binding: dict[str, Any] | None = None,
    **fields: Any,
) -> tuple[str, str]:
    """A poll-only api route to a :func:`session_target`, carrying the route's other ``fields``; ``(route, target
    name)``."""
    target = await session_target(api, uniq, target_kind, kind_settings=kind_settings, binding=binding)
    route = uniq("program-route").replace("_", "-")
    await api_route(api, route, target_kind, target, runs_as, **fields)
    return route, target


def _program(content: str) -> dict[str, str]:
    return {"content": content}


async def _notes(api: ApiClient) -> str:
    """A document of the owner's, uploaded through the media door; its media id."""
    return await uploaded_media(api, "notes.txt", "text/plain", _NOTES)


async def test_a_start_program_builds_the_whole_input_the_kind_is_handed_and_the_binding_reads(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    state_name = uniq("program_binding")
    await declare_state(api, state_name, "thread", {"last": {"type": "string"}})
    binding = {
        "states": [
            {"state": state_name, "input_injections": [{"jq": {"content": _READS_THE_BUILT_INPUT}, "into": "text"}]}
        ]
    }
    route, target = await _routed(
        api,
        uniq,
        runs_as,
        target_kind,
        kind_settings=_SHOW_UNSEEN,
        binding=binding,
        start_expr=_program(_BUILDS_THE_INPUT),
    )
    user = uniq("program-user")
    notes = await _notes(api)

    await route_message(api, route, user, "a", wait_seconds=0)
    session_id = await route_session(api, route, target_kind, target)
    first = await turn_reply(api, session_id, count=1)
    await operator_sends(api, route, api_thread_id(route, runs_as, user), "kept", "left out")
    await route_message(api, route, user, "b", wait_seconds=0, params={"file": notes})
    second = await turn_reply(api, session_id, count=2)
    await route_message(api, route, user, "c", wait_seconds=0)
    third = await turn_reply(api, session_id, count=3)

    assert first == "echo: 0 kept|none: a"
    assert second == "echo: 1 kept|none: b [.inbox/2/notes.txt text/plain] [assistant: kept]"
    assert third == "echo: 0 kept|none: c"


async def test_a_start_program_building_null_drops_the_input_and_its_message_is_the_next_turn_s_line(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    route, target = await _routed(
        api, uniq, runs_as, target_kind, kind_settings=_SHOW_UNSEEN, start_expr=_program(_SKIPS)
    )
    user = uniq("program-user")

    await route_message(api, route, user, "a", wait_seconds=0)
    session_id = await route_session(api, route, target_kind, target)
    assert await turn_reply(api, session_id, count=1) == "echo: a"
    await route_message(api, route, user, "skip", wait_seconds=0)
    dropped = await event(api, session_id, "input.dropped")
    started_by_then = len(await events_named(api, session_id, "turn.started"))
    await route_message(api, route, user, "b", wait_seconds=0)
    second = await turn_reply(api, session_id, count=2)

    assert dropped["data"]["cause"] == "no input"
    assert started_by_then == 1
    unsent = await api.request_raw(
        "GET", f"/api/conversations/{route}/messages/session-{session_id}-input-{dropped['data']['input_id']}"
    )
    assert unsent.status_code == 404, unsent.text
    assert second == "echo: b [user: skip]"


async def test_a_start_program_that_fails_fails_the_turn_and_answers_the_sender_with_the_error_text(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    route, target = await _routed(
        api, uniq, runs_as, target_kind, kind_settings={}, start_expr=_program(_FAILS_ON_BOOM)
    )

    await route_message(api, route, uniq("program-user"), "boom", wait_seconds=0)
    session_id = await route_session(api, route, target_kind, target)
    await event(api, session_id, "turn.ended")
    inputs = await input_ids(api, session_id, 1)
    answered = await route_reply(api, route, f"session-{session_id}-input-{inputs['boom']}")

    (failed,) = await events_named(api, session_id, "error")
    assert failed["data"]["code"] == "start_program_failed"
    assert "no input for boom" in failed["data"]["message"]
    assert await events_named(api, session_id, "message.final") == []
    assert answered["answer"] == ERROR_ANSWER_TEXT


async def test_a_missed_line_s_file_is_placed_in_the_turn_s_inbox_and_handed_with_the_line(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    route, target = await _routed(
        api, uniq, runs_as, target_kind, kind_settings=_SHOW_UNSEEN, start_expr=_program(_FAILS_ON_BOOM)
    )
    user = uniq("program-user")
    notes = await _notes(api)

    await route_message(api, route, user, "a", wait_seconds=0)
    session_id = await route_session(api, route, target_kind, target)
    assert await turn_reply(api, session_id, count=1) == "echo: a"
    # The message's turn fails before its kind ran: the message, its file among it, is owed to the next turn.
    await route_message(api, route, user, "boom", wait_seconds=0, attachments=[served_attachment("document", notes)])
    await event(api, session_id, "turn.ended", count=2)
    await route_message(api, route, user, "b", wait_seconds=0)

    assert await turn_reply(api, session_id, count=3) == (
        f"echo: b [user: boom .inbox/3/notes.txt text/plain] [assistant: {ERROR_ANSWER_TEXT}]"
    )


async def _final_replies(api: ApiClient, route: str, session_id: str, count: int) -> list[dict[str, Any]]:
    """The route's records of the session's first ``count`` finals, once each turn has ended."""
    await event(api, session_id, "turn.ended", count=count)
    finals = await events_named(api, session_id, "message.final")
    return [await route_reply(api, route, f"session-{session_id}-{final['seq']}") for final in finals[:count]]


async def test_a_reply_program_builds_each_final_s_reply_its_null_is_silence_and_its_failure_the_error_text(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    route, target = await _routed(api, uniq, runs_as, target_kind, kind_settings={}, reply_expr=_program(_REPLIES))
    user = uniq("program-user")

    sent = [await route_message(api, route, user, text, wait_seconds=0) for text in ("hello", "bad", "quiet")]
    session_id = await route_session(api, route, target_kind, target)
    said, failed, silent = await _final_replies(api, route, session_id, 3)

    assert (said["answer_status"], said["answer"], said["turn_message_id"]) == (
        "answered",
        "said: echo: hello",
        sent[0]["message_id"],
    )
    assert (failed["answer_status"], failed["answer"]) == ("error", ERROR_ANSWER_TEXT)
    assert (silent["answer_status"], silent["answer"], silent["turn_message_id"]) == ("silent", None, None)
    assert [ended["data"]["stopped"] for ended in await events_named(api, session_id, "turn.ended")] == [False] * 3


async def test_a_reply_program_builds_an_engine_originated_turn_s_reply(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    script = {"engine_event": "scheduled-wakeup", "engine_event_at": "rewind"}
    agent = await template(api, uniq, keep_running=True, kind_settings=script)
    route = uniq("program-route").replace("_", "-")
    await api_route(api, route, "agent", agent, runs_as, reply_expr=_program(_REPLIES))

    await route_message(api, route, uniq("program-user"), "hello", wait_seconds=0)
    session_id = await route_opened_session(api, route)
    await event(api, session_id, "turn.ended")
    # The engine raises its event while the holder waits on the rewind: no turn of the route's runs before it opens.
    await api.post(f"/api/sessions/{session_id}/rewind", json={"turn": 1})
    final = await engine_turn_final(api, session_id)
    reply = await route_reply(api, route, f"session-{session_id}-{final['seq']}")

    assert (reply["answer_status"], reply["answer"]) == ("answered", "said: engine: scheduled-wakeup")


@pytest.mark.parametrize("program", ["cancel_expr", "resume_expr", "extras_expr"])
async def test_a_program_only_a_tool_target_takes_is_refused_at_the_write(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str, program: str
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    target = await session_target(api, uniq, target_kind, kind_settings={})
    route = uniq("program-route").replace("_", "-")

    refused = await api.request_raw(
        "POST",
        f"/api/conversations/{route}",
        json={
            "door": "api:conversations-messages",
            "target_kind": target_kind,
            "target_name": target,
            "runs_as": runs_as,
            "start_expr": _program("{text: .message}"),
            "reply_expr": _program(".text"),
            program: _program("null"),
        },
    )

    assert refused.status_code == 400, refused.text
    noun = NON_TOOL_TARGET_NOUNS[target_kind]
    assert (
        f"conversation route {route} targets {noun}; {program} can only shape a tool target's turn"
        in refused.json()["error"]
    )
    await api.get(f"/api/conversations/{route}", expect=404)


@pytest.mark.parametrize("start_expr", [None, _GATHERS], ids=["default input", "start program"])
async def test_a_route_that_gathers_hands_one_turn_every_message_s_text_and_file_in_order(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str, start_expr: str | None
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    programs = {} if start_expr is None else {"start_expr": _program(start_expr)}
    route, target = await _routed(
        api,
        uniq,
        runs_as,
        target_kind,
        kind_settings={},
        overlap={"deliver": "all", "settle_seconds": 2},
        **programs,
    )
    user = uniq("program-user")
    notes = await _notes(api)

    await route_message(api, route, user, "one", wait_seconds=0)
    await route_message(api, route, user, "[file]", wait_seconds=0, attachments=[served_attachment("document", notes)])
    session_id = await route_session(api, route, target_kind, target)
    reply = await turn_reply(api, session_id, count=1)

    joined = "one\n\n[file]" if start_expr is None else "one+[file]"
    assert reply == f"echo: {joined} [.inbox/1/notes.txt text/plain]"
    assert len(await events_named(api, session_id, "turn.started")) == 1
