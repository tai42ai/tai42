"""An input's turn of a ``claude_code`` session on the holder's side, its engine and Claude Code real and its model
scripted: the input its model is asked, each of the engine's events logged as the vocabulary's with its frame's id,
the turn's figures in its one ``usage``, the template's options reaching Claude Code, and the errors a turn carries,
each with its text."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.api_routes import api_route, route_message
from tai42_e2e.claude_code_transcript import transcript_entries
from tai42_e2e.engine_home_files import kept_conversation, transcripts
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.media_uploads import uploaded_media
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.route_reply_texts import ERROR_ANSWER_TEXT
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_files import file_put
from tai42_e2e.session_log import event_names, events, frames
from tai42_e2e.session_route_targets import operator_sends, route_owner, served_attachment
from tai42_e2e.session_rows import state, turn_row
from tai42_e2e.session_setup import close
from tai42_e2e.stack import TaiStack

from ._claude_conversation import conversing, rewound, said
from ._claude_home import ledger, lines_below, recorded_rewind
from ._claude_support import (
    DONE,
    RESTARTED_STACK_CASE_TIMEOUT,
    SCRIPTED_LEG,
    asked_blocks,
    asked_texts,
    claude_session,
    connected,
    content_blocks,
    engine_home,
    error_codes,
    kind_events,
    model_held,
    ran_turn,
    sent_turn,
    session_workspace,
    signed_in,
    tool_call,
    turn_ended,
)

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files"),
    SCRIPTED_LEG,
]

#: The platform tool the sets' templates reach.
_TOOL = "e2e_echo"

_PNG = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]) + b"\x00" * 64

#: The line of words over the conversation's lines a turn is handed with its input.
_UNSEEN_HEADING = (
    "Messages of this conversation from before the one below, oldest first, one JSON object per line; "
    'an "assistant" line was sent in this conversation, but not by you:'
)

#: A route's start program that fails on the message ``see these``; every other is its text and the lines it is owed.
_FAILS_ON_SEE_THESE = 'if .message == "see these" then error("no input") else {text: .message, unseen: .turn.lines} end'


def _life_and_seq(frame_id: str) -> tuple[str, int]:
    """The life and the ``seq`` a frame id names."""
    life, _, seq = frame_id.rpartition("/")
    return life, int(seq)


async def test_a_text_turn_logs_its_final_and_ends_with_the_model_s_figures_in_one_usage(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([{"content": "Hello", "usage": {"input_tokens": 3, "output_tokens": 5}}])
    api, session_id, number = await ran_turn(claude_agent_stack, uniq, "say hello", tools=[_TOOL])

    (asked,) = llm_stub.message_turns
    assert "say hello" in asked_texts(asked)
    final, (name, usage) = await kind_events(api, session_id, number)
    assert final == ("message.final", {"text": "Hello", "structured": None})
    assert (name, usage["input_tokens"], usage["output_tokens"]) == ("usage", 3, 5)
    assert usage["cost_usd"] > 0
    assert "message.delta" not in await event_names(api, session_id)
    row = await turn_row(api, session_id, number, ended=True)
    assert (row["inputTokens"], row["outputTokens"], row["costUsd"]) == (3, 5, usage["cost_usd"]), row
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_turn_s_thinking_is_on_the_live_stream_alone_and_then_the_text_turn_s_events(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([{"thinking": "They greet me.", "content": "Hello"}])
    llm_stub.hold()
    api = await signed_in(claude_agent_stack, uniq)
    shown = {"thinking": {"type": "adaptive", "display": "summarized"}}
    session_id = await claude_session(api, uniq, kind_settings=shown)
    number = await sent_turn(api, session_id, "say hello")
    await model_held(llm_stub)
    joined = asyncio.Event()
    reading = asyncio.ensure_future(
        api.sse_until_event(f"/api/sessions/{session_id}/events", "turn.ended", reading=joined)
    )
    await asyncio.wait_for(joined.wait(), timeout=SESSION_DEADLINE)
    llm_stub.release()
    attached = frames(await asyncio.wait_for(reading, timeout=SESSION_DEADLINE))

    (asked,) = llm_stub.message_turns
    assert asked["thinking"] == {"type": "adaptive", "display": "summarized"}
    streamed = [
        (frame["event"], frame["seq"], frame["data"]["text"])
        for frame in attached
        if frame["event"] in {"reasoning.delta", "message.delta"}
    ]
    assert streamed == [("reasoning.delta", None, "They greet me."), ("message.delta", None, "Hello")]
    final, (name, _) = await kind_events(api, session_id, number)
    assert (final, name) == (("message.final", {"text": "Hello", "structured": None}), "usage")
    assert "reasoning.delta" not in await event_names(api, session_id)
    await close(api, session_id)


async def test_claude_code_reads_no_instructions_file_of_the_host(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([DONE])
    api, session_id, _ = await ran_turn(claude_agent_stack, uniq)

    (asked,) = llm_stub.message_turns
    # Claude Code hands the model each instructions file it read as "Contents of <path> (<whose>)".
    read = [Path(path) for path in re.findall(r"Contents of (\S+) \(", json.dumps(asked))]
    workspace = session_workspace(claude_agent_stack, session_id)
    assert [path for path in read if not path.is_relative_to(workspace)] == [], read
    await close(api, session_id)


async def test_each_event_carries_its_frame_s_id_in_the_order_the_engine_sent_them(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([DONE])
    api, session_id, number = await ran_turn(claude_agent_stack, uniq)

    framed = [
        _life_and_seq(str(frame["frame_id"]))
        for frame in await events(api, session_id)
        if frame["turn"] == number and frame["event"] in {"message.final", "usage"}
    ]
    (final_life, final_seq), (usage_life, usage_seq) = framed
    assert final_life == usage_life
    assert final_seq < usage_seq
    await close(api, session_id)


async def test_a_document_and_an_image_reach_the_model_as_the_image_and_the_inbox_path_of_the_document(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([DONE])
    api = await signed_in(claude_agent_stack, uniq)
    session_id = await claude_session(api, uniq)
    notes = await uploaded_media(api, "notes.txt", "text/plain", b"plain notes\n")
    shot = await uploaded_media(api, "shot.png", "image/png", _PNG)
    number = await sent_turn(api, session_id, "look", attachments=[notes, shot])
    await turn_ended(api, session_id, number)

    (asked,) = llm_stub.message_turns
    assert _image_source(_PNG) in [block.get("source") for block in asked_blocks(asked)]
    document = session_workspace(claude_agent_stack, session_id) / f".inbox/{number}/notes.txt"
    assert f"look\nAttached file: {document} (text/plain)\n" in asked_texts(asked)
    await close(api, session_id)


def _image_source(png: bytes) -> dict[str, str]:
    """The source of the image block the model is sent of ``png``."""
    return {"type": "base64", "media_type": "image/png", "data": base64.b64encode(png).decode()}


@pytest.mark.needs("setting:conversations:redis")
async def test_the_lines_a_session_missed_reach_the_model_as_its_message_s_first_block_with_their_files(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([DONE, DONE])
    runs_as, api = route_owner(claude_agent_stack, uniq)
    await connected(api, uniq)
    session_id = await claude_session(api, uniq)
    route, user = uniq("claude-route").replace("_", "-"), uniq("claude-user")
    await api_route(api, route, "session", session_id, runs_as, start_expr={"content": _FAILS_ON_SEE_THESE})
    notes = await uploaded_media(api, "notes.txt", "text/plain", b"plain notes\n")
    shot = await uploaded_media(api, "shot.png", "image/png", _PNG)

    sent = await route_message(api, route, user, "hello", wait_seconds=0)
    await turn_ended(api, session_id, 1)
    # The message's turn fails before the engine is sent it: the message and its files are owed to the next turn.
    files = [served_attachment("document", notes), served_attachment("image", shot)]
    await route_message(api, route, user, "see these", wait_seconds=0, attachments=files)
    await turn_ended(api, session_id, 2)
    await operator_sends(api, route, sent["thread_id"], "seen by hand")
    await route_message(api, route, user, "and now?", wait_seconds=0)
    await turn_ended(api, session_id, 3)

    unhanded, handed = llm_stub.message_turns
    assert [text for text in asked_texts(unhanded) if _UNSEEN_HEADING in text] == []
    inbox = session_workspace(claude_agent_stack, session_id) / ".inbox/3"
    files_named = [f"{inbox}/notes.txt (text/plain)", f"{inbox}/shot.png (image/png)"]
    missed = [
        {"role": "user", "content": "see these", "attachments": files_named},
        {"role": "assistant", "content": ERROR_ANSWER_TEXT},
        {"role": "assistant", "content": "seen by hand"},
    ]
    # Claude Code ends the text with a line break and names the image's copy in a block of its own after it.
    lines, image, text, _ = content_blocks(handed["messages"][-1]["content"])
    heading, *entries = lines["text"].splitlines()
    assert (heading, [json.loads(entry) for entry in entries]) == (_UNSEEN_HEADING, missed)
    assert (image["type"], image["source"]) == ("image", _image_source(_PNG))
    assert text["text"] == "and now?\n"
    await close(api, session_id)


async def test_the_engine_s_own_tool_calls_are_logged_with_their_results_in_their_order(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script(
        [tool_call("Read", file_path="notes.txt"), tool_call("Read", file_path="missing.txt"), {"content": "read it"}]
    )
    api = await signed_in(claude_agent_stack, uniq)
    session_id = await claude_session(api, uniq)
    await file_put(api, session_id, "notes.txt", b"plain notes")
    number = await sent_turn(api, session_id, "read the notes")
    await turn_ended(api, session_id, number)

    logged = await kind_events(api, session_id, number)
    assert [name for name, _ in logged] == [
        "tool.call",
        "tool.result",
        "tool.call",
        "tool.result",
        "message.final",
        "usage",
    ]
    read, notes, missing, refused = (data for _, data in logged[:4])
    assert (read["name"], read["arguments"]) == ("Read", {"file_path": "notes.txt"})
    assert (notes["call_id"], notes["ok"], notes["error"]) == (read["call_id"], True, None)
    assert "plain notes" in notes["result"]
    assert (missing["name"], missing["arguments"]) == ("Read", {"file_path": "missing.txt"})
    assert (refused["call_id"], refused["ok"], refused["result"]) == (missing["call_id"], False, None)
    assert refused["error"].startswith("File does not exist.")
    assert logged[4] == ("message.final", {"text": "read it", "structured": None})
    await close(api, session_id)


async def test_a_structured_reply_is_logged_on_its_final_and_the_output_format_reaches_the_model(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    schema = {"type": "object", "properties": {"status": {"type": "string"}}, "required": ["status"]}
    llm_stub.script([tool_call("StructuredOutput", status="green")])
    output_format = {"type": "json_schema", "schema": schema}
    api, session_id, number = await ran_turn(claude_agent_stack, uniq, kind_settings={"output_format": output_format})

    final = {"text": json.dumps({"status": "green"}, separators=(",", ":")), "structured": {"status": "green"}}
    assert ("message.final", final) in await kind_events(api, session_id, number)
    (asked,) = llm_stub.message_turns
    assert [tool["input_schema"] for tool in asked["tools"] if tool["name"] == "StructuredOutput"] == [schema]
    await close(api, session_id)


@pytest.mark.parametrize(
    ("bound", "replies", "subtype"),
    [
        ({"max_turns": 2}, [tool_call("Read", file_path="missing.txt")] * 3, "error_max_turns"),
        (
            {"max_budget_usd": 0.5},
            [{"content": "half way", "usage": {"input_tokens": 1_000_000, "output_tokens": 10}}],
            "error_max_budget_usd",
        ),
    ],
)
async def test_a_turn_ended_at_its_bound_logs_the_bound_then_its_usage(
    claude_agent_stack: TaiStack,
    llm_stub: LlmStub,
    uniq: Callable[[str], str],
    bound: dict[str, Any],
    replies: list[dict[str, Any]],
    subtype: str,
) -> None:
    llm_stub.script(replies)
    api, session_id, number = await ran_turn(claude_agent_stack, uniq, kind_settings=bound)

    *_, error, (name, _) = await kind_events(api, session_id, number)
    message = f"the turn ended at its bound: {subtype}"
    assert error == ("error", {"code": "turn_bound", "message": message, "fails_turn": True})
    assert await error_codes(api, session_id, number) == ["turn_bound"]
    assert name == "usage"
    await close(api, session_id)


@pytest.mark.parametrize("permission_mode", ["default", "acceptEdits", "plan"])
async def test_the_template_s_agents_and_permission_mode_reach_claude_code_with_the_turn(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], permission_mode: str
) -> None:
    llm_stub.script([DONE])
    agents = {"reviewer": {"description": "Reviews a change", "prompt": "Review the change."}}
    settings = {"agents": agents, "permission_mode": permission_mode}
    api, session_id, _ = await ran_turn(claude_agent_stack, uniq, kind_settings=settings)

    (asked,) = llm_stub.message_turns
    assert "- reviewer: Reviews a change (Tools: All tools)" in "\n".join(asked_texts(asked, "system"))
    (transcript,) = transcripts(engine_home(claude_agent_stack, session_id))
    assert [entry["permissionMode"] for entry in transcript_entries(transcript) if entry["type"] == "user"] == [
        permission_mode
    ]
    await close(api, session_id)


async def test_a_slash_command_of_the_template_reaches_claude_code_as_the_person_wrote_it(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([DONE])
    commands = {"deploy": "Deploy the change to $ARGUMENTS."}
    await ran_turn(claude_agent_stack, uniq, "/deploy staging", kind_settings={"slash_commands": commands})

    (asked,) = llm_stub.message_turns
    texts = asked_texts(asked)
    assert "<command-name>/deploy</command-name>\n<command-args>staging</command-args>" in "\n".join(texts)
    assert "Deploy the change to staging." in texts


async def test_claude_code_s_own_command_runs_as_the_person_wrote_it_with_no_model_call(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id, number = await ran_turn(claude_agent_stack, uniq, "/clear")

    assert llm_stub.message_turns == []
    assert await kind_events(api, session_id, number) == [
        ("usage", {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
    ]
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_the_connect_s_report_of_a_failed_server_is_logged_in_its_turn_which_goes_on(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([{"content": "done without it"}])
    servers = {"notes": {"type": "http", "url": "https://notes.acme.test/mcp"}}
    api, session_id, number = await ran_turn(claude_agent_stack, uniq, kind_settings={"mcp_servers": servers})

    logged = await kind_events(api, session_id, number)
    assert logged[:2] == [
        ("error", {"code": "engine_server_failed", "message": "the engine's MCP server notes is failed"}),
        ("message.final", {"text": "done without it", "structured": None}),
    ]
    assert [name for name, _ in logged[2:]] == ["usage"]
    await state(api, session_id, "idle")
    await close(api, session_id)


@pytest.mark.timeout(240)
async def test_a_resume_claude_code_refuses_is_logged_with_its_text_and_the_turn_goes_on_in_a_new_conversation(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq)
    await said(api, llm_stub, session_id, "one", "two")
    assert await rewound(api, session_id, 2) is False
    home = engine_home(claude_agent_stack, session_id)
    assert recorded_rewind(home) is not None
    (transcript,) = transcripts(home)
    transcript.unlink()
    llm_stub.script([{"content": "second"}])
    number = await sent_turn(api, session_id, "again")
    await turn_ended(api, session_id, number)

    refused = f"Claude Code returned an error result: No conversation found with session ID: {transcript.stem}"
    logged = await kind_events(api, session_id, number)
    assert logged[:2] == [
        ("error", {"code": "resume_failed", "message": f"{refused} (exit code: 1)"}),
        ("message.final", {"text": "second", "structured": None}),
    ]
    assert [name for name, _ in logged[2:]] == ["usage"]
    assert "session.failed" not in await event_names(api, session_id)
    assert [path.stem for path in transcripts(home)] == [kept_conversation(home)] != [transcript.stem]
    assert (len(ledger(home)), lines_below(home, number)) == (1, [])
    assert recorded_rewind(home) is None
    await close(api, session_id)


async def test_a_model_service_refusal_is_logged_with_its_text_and_the_turn_ends_with_its_usage(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    refusal = {"status": 403, "type": "permission_error", "message": "the key may not do this"}
    llm_stub.script([{"refusal": refusal}])
    api, session_id, number = await ran_turn(claude_agent_stack, uniq)

    assert len(llm_stub.message_turns) == 1
    told = "Failed to authenticate. API Error: 403 the key may not do this"
    assert await kind_events(api, session_id, number) == [
        ("error", {"code": "engine_result_error", "message": told, "fails_turn": True}),
        ("usage", {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}),
    ]
    await state(api, session_id, "idle")
    assert "session.failed" not in await event_names(api, session_id)
    await close(api, session_id)


async def _turn_stopped_at_three_seconds(
    stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], **fields: Any
) -> None:
    """A turn whose model answers nothing, on a template of ``fields``, is stopped at a timeout of three seconds."""
    llm_stub.script([DONE])
    llm_stub.hold()
    api = await signed_in(stack, uniq)
    session_id = await claude_session(api, uniq, **fields)
    number = await sent_turn(api, session_id, "hello")
    await model_held(llm_stub)
    ended = await turn_ended(api, session_id, number)
    llm_stub.release()

    message = "the turn ran longer than its timeout of 3 seconds; it was stopped"
    logged = await kind_events(api, session_id, number)
    assert logged[0] == ("error", {"code": "turn_timeout", "message": message, "fails_turn": True})
    assert await error_codes(api, session_id, number) == ["turn_timeout"]
    assert logged[-1] == ("usage", {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
    # The engine stopped it, not a person.
    assert ended["data"]["stopped"] is False
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_template_s_own_turn_timeout_stops_its_turn_before_the_deployment_s(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    await _turn_stopped_at_three_seconds(claude_agent_stack, llm_stub, uniq, kind_settings={"turn_timeout_seconds": 3})


@pytest.mark.timeout(RESTARTED_STACK_CASE_TIMEOUT)
@pytest.mark.needs("process:restart", "mutable")
async def test_a_turn_past_its_deadline_is_stopped_and_logged_with_the_deadline_s_text(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    with deployment_settings(claude_agent_stack, {"TAI_AGENTS_CLAUDE_TURN_TIMEOUT_SECONDS": "3"}):
        await _turn_stopped_at_three_seconds(claude_agent_stack, llm_stub, uniq)
