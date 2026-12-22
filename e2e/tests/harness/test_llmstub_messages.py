"""The scripted model server on the Anthropic Messages wire: what it answers, what it refuses, the hold a case
releases, and Claude Code itself running its turns against it."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tai42_e2e.llmstub import AUTHENTICATION_REFUSAL, LlmStub
from tai42_e2e.waiting import wait_for

pytestmark = pytest.mark.needs("no-stack")

#: A credential of the right shape; the stub reads none.
_PLACEHOLDER_KEY = "placeholder-not-a-key"

#: Claude Code as the engine runs it (its options, the Agent SDK's client, the bundled binary), in a process of its
#: own, against the stub at ``argv[1]``: it prints each result's text and usage as a JSON line.
_CLAUDE_CODE = """
import asyncio, json, sys
from pathlib import Path
from claude_agent_sdk import ClaudeSDKClient, ResultMessage
import tai42_e2e.engine_code
from engine.claude_binary import bundled_claude_path
from engine.options import build_options

async def main() -> None:
    options = build_options(
        {"permission_mode": "bypassPermissions", "settings": {"env": {"ANTHROPIC_BASE_URL": sys.argv[1]}}},
        workspace=Path(sys.argv[2]),
        home=Path(sys.argv[3]),
        credentials={"ANTHROPIC_API_KEY": sys.argv[4]},
        cli_path=bundled_claude_path(),
        write_log_line=lambda line: None,
    )
    async with ClaudeSDKClient(options) as client:
        await client.query("write the file")
        async for message in client.receive_response():
            if isinstance(message, ResultMessage):
                print(json.dumps({"result": message.result, "usage": message.usage, "error": message.is_error}))

asyncio.run(main())
"""


@pytest.fixture
def stub() -> Iterator[LlmStub]:
    server = LlmStub()
    server.start()
    yield server
    server.stop()


def _events(response: httpx.Response) -> list[tuple[str, dict[str, Any]]]:
    """Each server-sent event of ``response``: its name and its data."""
    events = []
    for frame in response.text.split("\n\n"):
        if frame:
            name, data = frame.split("\n")
            events.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return events


def _call(stub: LlmStub, **body: Any) -> httpx.Response:
    return httpx.post(f"{stub.root_url}/v1/messages", json={"model": "a-model", "messages": [], **body}, timeout=10)


def test_a_text_turn_streams_as_the_messages_api_s_events_with_its_usage(stub: LlmStub) -> None:
    stub.script([{"content": "Hello", "usage": {"input_tokens": 3, "output_tokens": 5}}])
    response = _call(stub, stream=True)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _events(response)
    assert [name for name, _ in events] == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    assert all(data["type"] == name for name, data in events)
    start = events[0][1]["message"]
    assert (start["role"], start["model"], start["content"], start["usage"]) == (
        "assistant",
        "a-model",
        [],
        {"input_tokens": 3, "output_tokens": 0},
    )
    assert events[2][1] == {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello"}}
    assert events[4][1]["delta"] == {"stop_reason": "end_turn", "stop_sequence": None}
    assert events[4][1]["usage"] == {"output_tokens": 5}
    assert stub.requests[-1]["stream"] is True


def test_a_turn_s_thinking_streams_as_a_signed_thinking_block_before_what_it_answers(stub: LlmStub) -> None:
    stub.script(
        [{"thinking": "weighing it", "content": "Hello"}, {"thinking": "a tool", "tool_call": {"name": "Read"}}]
    )
    events = _events(_call(stub, stream=True))
    blocks = [(data["index"], data["content_block"]) for name, data in events if name == "content_block_start"]
    assert blocks == [(0, {"type": "thinking", "thinking": "", "signature": ""}), (1, {"type": "text", "text": ""})]
    deltas = [(data["index"], data["delta"]) for name, data in events if name == "content_block_delta"]
    (_, signed) = deltas.pop(1)
    assert (signed["type"], bool(signed["signature"])) == ("signature_delta", True)
    assert deltas == [
        (0, {"type": "thinking_delta", "thinking": "weighing it"}),
        (1, {"type": "text_delta", "text": "Hello"}),
    ]
    called = _events(_call(stub, stream=True))
    starts = [data["content_block"]["type"] for name, data in called if name == "content_block_start"]
    assert starts == ["thinking", "tool_use"]


def test_tool_calls_stream_as_tool_use_blocks_their_input_in_one_delta(stub: LlmStub) -> None:
    stub.script([{"tool_calls": [{"name": "Bash", "arguments": {"command": "true"}}, {"name": "Read"}]}])
    events = _events(_call(stub, stream=True))
    starts = [data["content_block"] for name, data in events if name == "content_block_start"]
    assert [(block["type"], block["name"], block["input"]) for block in starts] == [
        ("tool_use", "Bash", {}),
        ("tool_use", "Read", {}),
    ]
    assert all(block["id"].startswith("toolu_") for block in starts)
    deltas = [data["delta"] for name, data in events if name == "content_block_delta"]
    assert deltas == [
        {"type": "input_json_delta", "partial_json": '{"command": "true"}'},
        {"type": "input_json_delta", "partial_json": "{}"},
    ]
    (stop,) = [data["delta"]["stop_reason"] for name, data in events if name == "message_delta"]
    assert stop == "tool_use"


@pytest.mark.parametrize("asked", [{"stream": True}, {}], ids=["streamed", "whole"])
def test_an_unscripted_call_is_a_loud_500(stub: LlmStub, asked: dict[str, Any]) -> None:
    unscripted = _call(stub, **asked)
    assert unscripted.status_code == 500
    assert unscripted.json()["error"]["message"] == "llmstub: no scripted turn for this call"


def test_a_call_that_asks_for_no_stream_is_answered_the_turn_as_one_message(stub: LlmStub) -> None:
    stub.script(
        [
            {"thinking": "weighing it", "content": "Hello", "usage": {"input_tokens": 3, "output_tokens": 5}},
            {"tool_call": {"name": "Bash", "arguments": {"command": "true"}}},
        ]
    )
    answered = _call(stub)
    assert answered.status_code == 200
    message = answered.json()
    thinking, text = message["content"]
    assert (thinking["type"], thinking["thinking"], bool(thinking["signature"])) == ("thinking", "weighing it", True)
    assert text == {"type": "text", "text": "Hello"}
    assert (message["type"], message["role"], message["model"]) == ("message", "assistant", "a-model")
    assert (message["stop_reason"], message["usage"]) == ("end_turn", {"input_tokens": 3, "output_tokens": 5})
    called = _call(stub).json()
    [block] = called["content"]
    assert (block["type"], block["name"], block["input"]) == ("tool_use", "Bash", {"command": "true"})
    assert called["stop_reason"] == "tool_use"


def test_a_scripted_refusal_is_the_service_s_error_answer_and_takes_its_turn(stub: LlmStub) -> None:
    refusal = {"status": 403, "type": "permission_error", "message": "not this key"}
    stub.script([{"refusal": refusal}, {"content": "next"}])
    refused = _call(stub, stream=True)
    assert refused.status_code == 403
    assert refused.json() == {"type": "error", "error": {"type": "permission_error", "message": "not this key"}}
    assert _events(_call(stub, stream=True))[2][1]["delta"]["text"] == "next"


def test_an_authentication_refusal_answers_every_call_until_the_reset_and_takes_no_turn(stub: LlmStub) -> None:
    stub.script([{"content": "after the reset"}])
    stub.refuse_authentication()
    refusal = {"type": "error", "error": {"type": "authentication_error", "message": AUTHENTICATION_REFUSAL}}
    schema = {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}
    for call in (
        _call(stub, stream=True),
        _call(stub, stream=True),
        _call(stub, stream=True, tools=[], output_config={"format": {"type": "json_schema", "schema": schema}}),
    ):
        assert (call.status_code, call.json()) == (401, refusal)
    assert stub.message_turns == []
    assert len(stub.requests) == 3
    stub.reset()
    stub.script([{"content": "after the reset"}])
    assert _events(_call(stub, stream=True))[2][1]["delta"]["text"] == "after the reset"


def test_the_calls_that_took_a_turn_are_kept_apart_from_the_session_s_naming(stub: LlmStub) -> None:
    stub.script([{"content": "the turn's"}])
    schema = {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}
    _call(stub, stream=True, tools=[], output_config={"format": {"type": "json_schema", "schema": schema}})
    _call(stub, stream=True, tools=[{"name": "Bash"}])
    assert [call["tools"] for call in stub.message_turns] == [[{"name": "Bash"}]]
    stub.reset()
    assert stub.message_turns == []


def test_a_subagent_s_calls_take_the_turns_scripted_for_its_prompt_and_the_main_thread_s_its_own(stub: LlmStub) -> None:
    stub.script([{"content": "the main thread's"}])
    stub.script_agent("review the change", [{"content": "the subagent's"}])
    subagent = [{"role": "user", "content": [{"type": "text", "text": "review the change"}]}]
    assert _events(_call(stub, stream=True, messages=subagent))[2][1]["delta"]["text"] == "the subagent's"
    assert _events(_call(stub, stream=True))[2][1]["delta"]["text"] == "the main thread's"
    assert _call(stub, stream=True, messages=subagent).status_code == 500
    stub.reset()
    stub.script([{"content": "after the reset"}])
    assert _events(_call(stub, stream=True, messages=subagent))[2][1]["delta"]["text"] == "after the reset"


def test_a_held_reply_is_sent_once_released_its_request_recorded_meanwhile(stub: LlmStub) -> None:
    stub.script([{"content": "after the hold"}])
    stub.hold()
    answered: list[httpx.Response] = []
    caller = threading.Thread(target=lambda: answered.append(_call(stub, stream=True)))
    caller.start()
    wait_for(lambda: stub.held_replies == 1, deadline=10, message="the reply was never held")
    assert len(stub.requests) == 1
    assert not answered
    stub.release()
    caller.join(10)
    assert stub.held_replies == 0
    assert _events(answered[0])[2][1]["delta"]["text"] == "after the hold"


def test_the_call_that_names_a_session_is_answered_with_a_title_and_takes_no_scripted_turn(stub: LlmStub) -> None:
    stub.script([{"content": "the turn's"}])
    schema = {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}
    naming = _call(stub, stream=True, tools=[], output_config={"format": {"type": "json_schema", "schema": schema}})
    assert json.loads(_events(naming)[2][1]["delta"]["text"]) == {"title": "Scripted session"}
    assert _events(_call(stub, stream=True, tools=[{"name": "Bash"}]))[2][1]["delta"]["text"] == "the turn's"
    assert len(stub.requests) == 2


def test_reset_sends_a_held_reply(stub: LlmStub) -> None:
    stub.script([{"content": "sent"}])
    stub.hold()
    answered: list[httpx.Response] = []
    caller = threading.Thread(target=lambda: answered.append(_call(stub, stream=True)))
    caller.start()
    wait_for(lambda: stub.held_replies == 1, deadline=10, message="the reply was never held")
    stub.reset()
    caller.join(10)
    assert answered[0].status_code == 200


def test_claude_code_runs_a_tool_call_and_its_final_reply_against_the_stub(stub: LlmStub, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    written = workspace / "made-by-claude-code.txt"
    stub.script(
        [
            {"tool_call": {"name": "Bash", "arguments": {"command": f"echo done > {written}", "description": "write"}}},
            {"content": "The file is written.", "usage": {"input_tokens": 7, "output_tokens": 4}},
        ]
    )
    # A clean environment: Claude Code reads nothing of the host's but what the case gives it.
    ran = subprocess.run(
        [sys.executable, "-c", _CLAUDE_CODE, stub.root_url, str(workspace), str(home), _PLACEHOLDER_KEY],
        env={"PATH": "/usr/bin:/bin", "HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr
    (result,) = [json.loads(line) for line in ran.stdout.splitlines()]
    assert (result["result"], result["error"]) == ("The file is written.", False)
    assert (result["usage"]["input_tokens"], result["usage"]["output_tokens"]) == (7, 4)
    assert written.read_text() == "done\n"
    # Beside the conversation's two calls, the one that names the session.
    turn_calls = [call for call in stub.requests if call["tools"]]
    assert len(stub.requests) == len(turn_calls) + 1
    assert [call["stream"] for call in turn_calls] == [True, True]
    tool_result = turn_calls[1]["messages"][-1]["content"][-1]
    assert tool_result["type"] == "tool_result"
