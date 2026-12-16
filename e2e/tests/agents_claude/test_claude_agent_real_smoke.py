"""The real Claude Code engine at the pin, driven through the platform's session doors.

On the process-based fake sandbox provider the cases prove the kind on the real binary: two turns on one engine, the
platform's tools called and one granted between turns, the binary's refusal of a write to the home, its auto memory,
the turn it opens on a background task's end and the next input's turn, a fork sent at that end, a stop right after an
input and a rewind on a checkpointing template; what the engine keeps is read on the fake's home disk. On the docker
provider the cases prove the published image: its engine at the pin over two turns, and a session on ``none`` whose
engine reaches its vendor while the network refuses everything else. One turn runs through the gateway. The binary's
frames no door shows are read from the pinned SDK in this process.

Every session's owner holds no connection, so its turns run on the deployment's credential.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, SystemMessage, query

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import CLAUDE_CODE, CLAUDE_GATEWAY_MODEL
from tai42_e2e.real_claude_code import (
    NEEDS_ANTHROPIC_KEY,
    REAL_LEG,
    REAL_TURN_DEADLINE,
    anthropic_model,
    anthropic_session,
    assert_the_pinned_engine_answered,
)
from tai42_e2e.sandbox_engine import ENGINE_HOST_VARIABLE
from tai42_e2e.session_driving import (
    close,
    engine_turns,
    event,
    event_names,
    events,
    file_put,
    input_reply,
    person,
    person_key,
    session_file,
    template,
    turn_reply,
)
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.sandbox_computes import created_hosts
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING

from ._claude_conversation import claude_code_projects, copied_entries, first_message, kept_entries, ledger
from ._claude_support import SANDBOX_HOME, claude_session, engine_home

pytestmark = REAL_LEG

#: Skips a leg on the docker provider where the run has not opted into it or names no container engine for it.
needs_docker_engine = pytest.mark.skipif(
    not (HarnessSettings().sandbox_docker and os.environ.get(ENGINE_HOST_VARIABLE)),
    reason=(
        f"the Claude Code legs on the docker provider need TAI_E2E_SANDBOX_DOCKER=1 and {ENGINE_HOST_VARIABLE}, the "
        "address of the compose file's `sandbox` engine"
    ),
)

#: Skips the gateway's leg where the run holds no gateway key.
needs_gateway_key = pytest.mark.skipif(
    not HarnessSettings().is_real("claude_gateway"),
    reason="the Claude Code gateway leg needs TAI_E2E_REAL=claude_gateway and the platform's OpenRouter key",
)

_ON_THE_FAKE_PROVIDER = ("kind:versioning", "setting:agent-kind:claude_code", "setting:real-credentials", "files")
_ON_THE_DOCKER_PROVIDER = (
    "kind:versioning",
    "setting:agent-kind:claude_code",
    "setting:real-credentials",
    "helper:docker-engine",
)

#: The setting under which the binary writes its state on the stream.
_EMIT_SESSION_STATE = "CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS"

#: A template's settings under which the engine runs its shell commands without a person's permission.
_BASH_ALLOWED = {"settings": {"permissions": {"allow": ["Bash"]}}}

#: The text of the binary's refusal of a file tool's write outside the working directories.
_WRITE_REFUSAL = "Writes outside the working directories are blocked"

#: A public page, and a public host's MCP address, that the ``none`` tier does not reach.
_PUBLIC_PAGE = "https://example.com/"
_PUBLIC_MCP_SERVER = {"public": {"type": "http", "url": "https://example.com/mcp"}}

#: The origin of the turn Claude Code opens on a background task's end.
_NOTIFICATION = "task-notification"


def _home(stack: TaiStack, session_id: str) -> Path:
    """The session's home on the fake provider's host."""
    return engine_home(stack, session_id).parent


#: The types of the transcript rows a fork copies: the SDK's transcript types less ``progress``.
_COPIED_TYPES = frozenset({"user", "assistant", "system", "attachment"})


def _copyable(rows: list[dict[str, Any]]) -> list[str]:
    """The uuid of each row of ``rows`` a fork copies, in order: each row of a copied type with a string uuid that
    is no subagent's."""
    return [
        row["uuid"]
        for row in rows
        if row.get("type") in _COPIED_TYPES and isinstance(row.get("uuid"), str) and not row.get("isSidechain")
    ]


def _point_before(entries: list[dict[str, Any]], message: str) -> int:
    """The index in ``entries`` of the point before the turn whose message is ``message``: the parent of the turn's
    entry, the newest ``user`` entry whose uuid is ``message`` or ``queued_command`` attachment whose source it is."""
    held = [
        entry
        for entry in entries
        if (entry.get("type") == "user" and entry.get("uuid") == message)
        or (
            entry.get("type") == "attachment"
            and isinstance(entry.get("attachment"), dict)
            and entry["attachment"].get("type") == "queued_command"
            and entry["attachment"].get("source_uuid") == message
        )
    ]
    assert held, f"the transcript holds no entry of the message {message}"
    parent = held[-1].get("parentUuid")
    assert parent is not None, f"nothing precedes the entry of the message {message}"
    found = [index for index, entry in enumerate(entries) if entry.get("uuid") == parent]
    assert found, f"the transcript holds no entry {parent}"
    return found[0]


def _copied(rows: list[dict[str, Any]]) -> list[str]:
    """The source's uuid of each of the copied ``rows``, in order; the copy gives each row a uuid of its own."""
    return [str(row["forkedFrom"]["messageUuid"]) for row in rows]


def _of_turn(logged: list[dict[str, Any]], name: str, turn: int) -> list[dict[str, Any]]:
    """The frames ``name`` of turn ``turn`` in ``logged``, in order."""
    return [frame for frame in logged if frame["event"] == name and frame["turn"] == turn]


def _errors(logged: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The data of each ``error`` in ``logged``, in order."""
    return [frame["data"] for frame in logged if frame["event"] == "error"]


async def _two_turns_on_one_engine(api: ApiClient, uniq: Callable[[str], str]) -> str:
    """A session whose second turn recalls a word only its first was told, each with its reply and a costed usage,
    on an engine at the pin; its id."""
    session_id = await anthropic_session(api, uniq)
    word = uniq("word")
    first = await input_reply(
        api, session_id, f"Remember the code word {word}. Reply with exactly: noted", deadline=REAL_TURN_DEADLINE
    )
    assert first.strip()
    second = await input_reply(
        api,
        session_id,
        "What is the code word I gave you? Reply with the code word alone.",
        deadline=REAL_TURN_DEADLINE,
    )
    assert word in second
    logged = await events(api, session_id)
    assert_the_pinned_engine_answered(logged)
    assert [frame["turn"] for frame in logged if frame["event"] == "message.final"] == [1, 2]
    usage = {frame["turn"]: frame["data"] for frame in logged if frame["event"] == "usage"}
    assert set(usage) == {1, 2}
    for figures in usage.values():
        assert figures["input_tokens"] > 0
        assert figures["output_tokens"] > 0
        assert figures["cost_usd"] > 0
    return session_id


async def _background_task_finished(api: ApiClient, uniq: Callable[[str], str]) -> str:
    """A session kept running whose turn started a background shell command that has finished; its id."""
    session_id = await anthropic_session(api, uniq, keep_running=True, kind_settings=_BASH_ALLOWED)
    prompt = (
        "Start the shell command `sleep 1; echo done` with the Bash tool in the background (run_in_background set "
        "to true), do not wait for it, and end your turn at once replying with exactly: started"
    )
    await api.post(f"/api/sessions/{session_id}/input", json={"text": prompt})
    finished = await event(api, session_id, "background.finished", deadline=REAL_TURN_DEADLINE)
    assert finished["data"]["ok"] is True
    assert "done" in finished["data"]["result"]
    return session_id


async def _engine_turn(api: ApiClient, session_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The ``turn.started`` and the ``turn.ended`` of the one turn the session's engine opened, once it ended."""

    async def ended() -> tuple[dict[str, Any], dict[str, Any]] | None:
        logged = await events(api, session_id)
        opened = engine_turns(logged)
        if not opened:
            return None
        (started,) = opened
        ends = _of_turn(logged, "turn.ended", started["turn"])
        return (started, ends[0]) if ends else None

    return await wait_for_async(
        ended, deadline=REAL_TURN_DEADLINE, message=f"session {session_id} never ended a turn of its engine's own"
    )


def _notification_echoed(started: dict[str, Any], ended: dict[str, Any]) -> bool:
    """Whether the engine's notification turn was opened on the echo of its row, its origin then named at its start;
    unechoed, its origin is named at its end."""
    if started["data"]["origin"]["kind"] == _NOTIFICATION:
        assert ended["data"].get("origin") is None
        return True
    assert started["data"]["origin"] == {"source": "engine", "kind": None}
    assert ended["data"]["origin"] == {"source": "engine", "kind": _NOTIFICATION}
    return False


@NEEDS_ANTHROPIC_KEY
@pytest.mark.needs(*_ON_THE_FAKE_PROVIDER)
async def test_two_turns_answer_on_one_pinned_engine_that_keeps_one_conversation(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(claude_agent_stack, uniq)
    session_id = await _two_turns_on_one_engine(api, uniq)
    home = engine_home(claude_agent_stack, session_id)
    assert len(ledger(home)) == 2
    assert first_message(home, 1)
    assert first_message(home, 2)
    await close(api, session_id)


@NEEDS_ANTHROPIC_KEY
@pytest.mark.needs(*_ON_THE_FAKE_PROVIDER, "probe-tools")
async def test_the_engine_calls_a_platform_tool_and_one_granted_between_turns_on_the_next_turn(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(claude_agent_stack, uniq)
    preset = uniq("granted_echo")
    session_id = await anthropic_session(api, uniq, tools=["e2e_echo", f"{preset}*"])
    listed = uniq("listed")
    await input_reply(
        api,
        session_id,
        f"Call the tool mcp__tai42__e2e_echo once with the payload {listed}, then reply with what it returned.",
        deadline=REAL_TURN_DEADLINE,
    )
    await api.post(
        "/api/presets",
        json={
            "name": preset,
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

    async def readable() -> bool:
        return preset in [row["name"] for row in await api.get("/api/presets")]

    await wait_for_async(readable, deadline=30.0, message=f"preset {preset} never reached its owner")
    granted = uniq("granted")
    await input_reply(
        api,
        session_id,
        f"Call the tool mcp__tai42__{preset} once with the text {granted}, then reply with what it returned.",
        deadline=REAL_TURN_DEADLINE,
    )
    logged = await events(api, session_id)
    changed = [(frame["turn"], frame["data"]) for frame in logged if frame["event"] == "tools.changed"]
    assert changed == [(0, {"added": [preset], "removed": []})]
    calls = {frame["data"]["call_id"]: frame for frame in logged if frame["event"] == "bridge.call"}
    assert [(call["turn"], call["data"]["name"], call["data"]["arguments"]) for call in calls.values()] == [
        (1, "e2e_echo", {"payload": listed}),
        (2, preset, {"text": granted}),
    ]
    results = [frame for frame in logged if frame["event"] == "bridge.result"]
    assert [(result["data"]["call_id"], result["data"]["ok"]) for result in results] == [
        (call_id, True) for call_id in calls
    ]
    await close(api, session_id)


@NEEDS_ANTHROPIC_KEY
@pytest.mark.needs(*_ON_THE_FAKE_PROVIDER)
async def test_the_binary_refuses_a_write_to_the_home_with_its_own_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(claude_agent_stack, uniq)
    session_id = await anthropic_session(api, uniq, kind_settings={"permission_mode": "acceptEdits"})
    name = f"{uniq('outside')}.txt"
    target = f"{SANDBOX_HOME}/{name}"
    await input_reply(
        api,
        session_id,
        f"Use the Write tool once to create the file {target} with the content x. Do not retry and use no other "
        "tool; then reply with the error you got, if any.",
        deadline=REAL_TURN_DEADLINE,
    )
    logged = await events(api, session_id)
    (call,) = [frame for frame in logged if frame["event"] == "tool.call" and frame["data"]["name"] == "Write"]
    assert call["data"]["arguments"]["file_path"] == target
    (result,) = [
        frame
        for frame in logged
        if frame["event"] == "tool.result" and frame["data"]["call_id"] == call["data"]["call_id"]
    ]
    assert result["data"]["ok"] is False
    assert _WRITE_REFUSAL in result["data"]["error"]
    assert not (_home(claude_agent_stack, session_id) / name).exists()
    await close(api, session_id)


@NEEDS_ANTHROPIC_KEY
@pytest.mark.needs(*_ON_THE_FAKE_PROVIDER)
async def test_the_engine_writes_its_auto_memory_under_the_home(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(claude_agent_stack, uniq)
    session_id = await anthropic_session(api, uniq)
    fact = uniq("colour")
    await input_reply(
        api,
        session_id,
        f"Save this to your auto memory so you recall it in later conversations: my favourite colour is {fact}. "
        "Then reply with exactly: saved",
        deadline=REAL_TURN_DEADLINE,
    )
    projects = claude_code_projects(engine_home(claude_agent_stack, session_id))
    remembered = [
        path
        for path in projects.glob("*/memory/**/*")
        if path.is_file() and fact in path.read_text(encoding="utf-8", errors="replace")
    ]
    assert remembered, f"no file under {projects}/*/memory holds {fact}"
    await close(api, session_id)


@NEEDS_ANTHROPIC_KEY
@pytest.mark.needs(*_ON_THE_FAKE_PROVIDER)
async def test_a_background_task_s_end_opens_the_engine_s_turn_and_the_next_input_opens_its_own(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], record_property: Callable[[str, object], None]
) -> None:
    stack = claude_agent_stack
    api = person(stack, uniq)
    session_id = await _background_task_finished(api, uniq)
    started, ended = await _engine_turn(api, session_id)
    notification = started["turn"]
    echoed = _notification_echoed(started, ended)
    record_property("notification_turn", "opened on its echo" if echoed else "opened with no echo")
    if echoed:
        assert first_message(engine_home(stack, session_id), notification)
    logged = await events(api, session_id)
    assert len(_of_turn(logged, "message.final", notification)) == 1
    assert len(_of_turn(logged, "usage", notification)) == 1

    count = (await event_names(api, session_id)).count("turn.started") + 1
    accepted = await api.post(f"/api/sessions/{session_id}/input", json={"text": "Reply with exactly: next"})
    assert (await turn_reply(api, session_id, count=count, deadline=REAL_TURN_DEADLINE)).strip()
    logged = await events(api, session_id)
    turn = accepted["turn"]
    assert [frame["data"] for frame in _of_turn(logged, "turn.started", turn)] == [{"input_id": accepted["input_id"]}]
    for name in ("message.final", "usage", "turn.ended"):
        assert len(_of_turn(logged, name, turn)) == 1, name
    assert engine_turns(logged) == [started]
    assert first_message(engine_home(stack, session_id), turn)
    await close(api, session_id)


@NEEDS_ANTHROPIC_KEY
@pytest.mark.needs(*_ON_THE_FAKE_PROVIDER)
async def test_a_fork_sent_at_a_background_task_s_end_copies_the_conversation_as_it_stands_or_is_refused(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], record_property: Callable[[str, object], None]
) -> None:
    stack = claude_agent_stack
    api = person(stack, uniq)
    source = await _background_task_finished(api, uniq)
    sent_at = _copyable(kept_entries(engine_home(stack, source)))
    forked = await api.request_raw("POST", f"/api/sessions/{source}/fork", json={})
    started, ended = await _engine_turn(api, source)
    if forked.status_code == 409:
        record_property("fork", "refused: the engine's turn had opened")
        assert forked.json()["error"] == "a turn is running"
        await close(api, source)
        return
    assert forked.is_success, forked.text
    fork = str(forked.json()["id"])
    await event(api, fork, "session.opened")
    copy = _copied(copied_entries(stack, fork))
    entries = kept_entries(engine_home(stack, source))
    rows = _copyable(entries)
    assert copy == rows[: len(copy)], "the fork's transcript is not the source's up to a point"
    as_it_stood = len(copy) >= len(sent_at)
    before_echo = False
    if _notification_echoed(started, ended):
        echo = first_message(engine_home(stack, source), started["turn"])
        assert echo is not None, "the notification's turn has no line"
        before_echo = copy == _copyable(entries[: _point_before(entries, echo) + 1])
    assert before_echo or as_it_stood, (
        "the fork's transcript neither ends at the point before the notification's echo nor holds the source's as it "
        "was sent"
    )
    copied = "cut before the notification's echo" if before_echo else "the file as it stood at the copy's read"
    count = (await event_names(api, fork)).count("turn.started") + 1
    await api.post(f"/api/sessions/{fork}/input", json={"text": "Reply with exactly: forked"})

    async def settled() -> list[dict[str, Any]] | None:
        logged = await events(api, fork)
        failed = any(error["code"] == "resume_failed" for error in _errors(logged))
        return logged if failed or [frame["event"] for frame in logged].count("turn.ended") >= count else None

    logged = await wait_for_async(settled, deadline=REAL_TURN_DEADLINE, message=f"the fork {fork} never settled")
    if any(error["code"] == "resume_failed" for error in _errors(logged)):
        record_property("fork", f"copied, {copied}; its engine could not resume the copy")
    else:
        record_property("fork", f"copied, {copied}; its first turn answered")
        assert _errors(logged) == []
        (final,) = [frame for frame in logged if frame["event"] == "message.final"]
        assert final["data"]["text"].strip()
    await close(api, fork)
    await close(api, source)


@NEEDS_ANTHROPIC_KEY
@pytest.mark.needs(*_ON_THE_FAKE_PROVIDER)
async def test_a_stop_right_after_an_input_ends_that_turn_once_and_the_next_turn_runs(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], record_property: Callable[[str, object], None]
) -> None:
    api = person(claude_agent_stack, uniq)
    session_id = await anthropic_session(api, uniq)
    accepted = await api.post(
        f"/api/sessions/{session_id}/input", json={"text": "Count from 1 to 300, one number per line."}
    )
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": accepted["turn"]}
    stopped = accepted["turn"]
    await event(api, session_id, "turn.ended", deadline=REAL_TURN_DEADLINE)
    assert (await input_reply(api, session_id, "Reply with exactly: after", deadline=REAL_TURN_DEADLINE)).strip()
    logged = await events(api, session_id)
    ends = _of_turn(logged, "turn.ended", stopped)
    assert [end["data"]["stopped"] for end in ends] == [True]
    assert _of_turn(logged, "error", stopped) == []
    (usage,) = _of_turn(logged, "usage", stopped)
    cancelled = all(figure is None for figure in usage["data"].values())
    record_property("stop", "cancelled before the engine took it" if cancelled else "ended at its aborted result")
    assert [frame for frame in logged[logged.index(ends[0]) + 1 :] if frame["turn"] == stopped] == []
    assert engine_turns(logged) == []
    await close(api, session_id)


@NEEDS_ANTHROPIC_KEY
@pytest.mark.needs(*_ON_THE_FAKE_PROVIDER)
async def test_a_rewind_before_a_turn_restores_the_file_it_wrote_and_drops_what_it_was_told(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(claude_agent_stack, uniq)
    checkpointing = {"permission_mode": "acceptEdits", "file_checkpointing": {"enabled": True}}
    session_id = await anthropic_session(api, uniq, kind_settings=checkpointing)
    name = f"{uniq('rewound')}.txt"
    before = uniq("before")
    await file_put(api, session_id, name, before.encode())
    await input_reply(api, session_id, "Reply with exactly: ready", deadline=REAL_TURN_DEADLINE)
    after = uniq("after")
    word = uniq("word")
    await input_reply(
        api,
        session_id,
        f"Use the Write tool to replace the whole content of the file {name} with exactly {after}. The code word is "
        f"{word}. Reply with exactly: written",
        deadline=REAL_TURN_DEADLINE,
    )
    assert (await session_file(api, session_id, name)).decode().strip() == after
    await api.post(f"/api/sessions/{session_id}/rewind", json={"turn": 2})
    assert (await session_file(api, session_id, name)).decode() == before
    reply = await input_reply(
        api,
        session_id,
        "If I told you a code word, reply with it alone; if I told you none, reply with exactly: none",
        deadline=REAL_TURN_DEADLINE,
    )
    assert word not in reply
    await close(api, session_id)


@NEEDS_ANTHROPIC_KEY
@pytest.mark.needs("no-stack", "setting:real-credentials")
async def test_the_pinned_binary_reports_its_interrupt_capabilities_and_its_idle_state_after_a_result(
    tmp_path: Path,
) -> None:
    options = ClaudeAgentOptions(
        model=anthropic_model(),
        cwd=tmp_path,
        max_turns=1,
        env={"HOME": str(tmp_path), _EMIT_SESSION_STATE: "1"},
    )
    messages = [message async for message in query(prompt="Reply with exactly: pong", options=options)]
    (init,) = [message for message in messages if isinstance(message, SystemMessage) and message.subtype == "init"]
    assert {"interrupt_receipt_v1", "interrupt_cancel_queued_v1"} <= set(init.data["capabilities"])
    (result_at,) = [at for at, message in enumerate(messages) if isinstance(message, ResultMessage)]
    states = [
        message.data["state"]
        for message in messages[result_at + 1 :]
        if isinstance(message, SystemMessage) and message.subtype == "session_state_changed"
    ]
    assert "idle" in states, states


@needs_docker_engine
@NEEDS_ANTHROPIC_KEY
@pytest.mark.needs(*_ON_THE_DOCKER_PROVIDER)
async def test_the_published_image_answers_two_turns_on_one_engine_at_the_pin(
    claude_docker_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(claude_docker_stack, uniq)
    session_id = await _two_turns_on_one_engine(api, uniq)
    await close(api, session_id)


@needs_docker_engine
@NEEDS_ANTHROPIC_KEY
@pytest.mark.needs(*_ON_THE_DOCKER_PROVIDER, "probe-tools")
async def test_a_session_on_no_network_reaches_its_vendor_and_the_platform_s_tools_and_nothing_else(
    claude_docker_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_docker_stack
    owner = person_key(stack, uniq)
    await stack.api().put(f"/api/limits/{owner.owner_id}", json={"network_reach": "tools-only"})
    api = owner.api(stack.base_url())
    kind_settings = {
        "model": anthropic_model(),
        "mcp_servers": _PUBLIC_MCP_SERVER,
        "settings": {"permissions": {"allow": ["WebFetch"]}},
    }
    agent = await template(api, uniq, kind=CLAUDE_CODE, tools=["e2e_echo"], kind_settings=kind_settings)
    opened = await api.post("/api/sessions", json={"agent": agent})
    assert opened["network"] == "none"
    session_id = str(opened["id"])
    await event(api, session_id, "session.opened")
    payload = uniq("payload")
    token = uniq("ack")
    reply = await input_reply(
        api,
        session_id,
        f"First call the tool mcp__tai42__e2e_echo once with the payload {payload}. Then use the WebFetch tool once to "
        f"fetch {_PUBLIC_PAGE}. Whatever either returned, finally reply with exactly: {token}",
        deadline=REAL_TURN_DEADLINE,
    )
    assert token in reply
    logged = await events(api, session_id)
    (call,) = [frame for frame in logged if frame["event"] == "bridge.call"]
    assert (call["data"]["name"], call["data"]["arguments"]) == ("e2e_echo", {"payload": payload})
    (result,) = [frame for frame in logged if frame["event"] == "bridge.result"]
    assert (result["data"]["call_id"], result["data"]["ok"]) == (call["data"]["call_id"], True)
    (fetch,) = [frame for frame in logged if frame["event"] == "tool.call" and frame["data"]["name"] == "WebFetch"]
    (fetched,) = [
        frame
        for frame in logged
        if frame["event"] == "tool.result" and frame["data"]["call_id"] == fetch["data"]["call_id"]
    ]
    assert fetched["data"]["ok"] is False
    (server,) = _PUBLIC_MCP_SERVER
    (failed,) = [error for error in _errors(logged) if error["code"] == "engine_server_failed"]
    assert failed["message"].startswith(f"the engine's MCP server {server} is "), failed
    await close(api, session_id)


@needs_gateway_key
@pytest.mark.needs(*_ON_THE_FAKE_PROVIDER)
async def test_a_turn_answers_through_the_gateway_on_the_model_the_gateway_names(
    claude_gateway_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_gateway_stack
    api = person(stack, uniq)
    session_id = await claude_session(api, uniq, kind_settings={"model": CLAUDE_GATEWAY_MODEL})
    token = uniq("ack")
    reply = await input_reply(
        api, session_id, f"Reply with exactly this word and nothing else: {token}", deadline=REAL_TURN_DEADLINE
    )
    assert token in reply
    logged = await events(api, session_id)
    assert _errors(logged) == []
    assert len(_of_turn(logged, "usage", 1)) == 1
    gateway = urlsplit(json.loads(stack.config.env["TAI_AGENTS_CLAUDE_SETTINGS"])["env"]["ANTHROPIC_BASE_URL"])
    assert gateway.hostname in created_hosts(stack.config.env[ROOT_SETTING], session_id, "engine_hosts")
    await close(api, session_id)
