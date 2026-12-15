"""An input's turn of a ``claude_code`` session on the holder's side: the ``turn`` frame its input becomes, each frame
of the engine's logged as the vocabulary's event with its frame's id, the figures summed into the turn's one
``usage``, the template's options handed with each turn, and the errors a turn carries, each with its text."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.session_driving import close, event_names, events, media_upload, state, turn_row
from tai42_e2e.stack import TaiStack

from ._claude_support import engine_home, kind_events, played, playing, sent_turn, steps, turn_ended, written_down

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

#: The platform tool the sets' templates reach.
_TOOL = "e2e_echo"


def _seq(frame_id: str, engine_id: str) -> int:
    """The ``seq`` of a frame id of the life ``engine_id``."""
    life, _, seq = frame_id.rpartition("/")
    assert life == engine_id, frame_id
    return int(seq)


async def test_a_text_turn_logs_its_final_with_its_frame_and_ends_with_its_figures_summed_into_one_usage(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, tools=[_TOOL])
    turn = [
        {"event": "message.delta", "data": {"text": "Hel"}},
        {"event": "message.final", "data": {"text": "Hello"}},
        {"figures": {"input_tokens": 3, "output_tokens": None, "cost_usd": 0.25}},
        {"figures": {"input_tokens": 5, "output_tokens": None, "cost_usd": 0.5}},
    ]
    number = await played(api, session_id, turn)

    (written,) = await written_down(engine_home(claude_agent_stack, session_id), "turns", 1)
    frame = written["frame"]
    assert (frame["turn"], frame["input"]) == (number, {"text": steps(turn), "attachments": [], "unseen": []})
    assert _TOOL in [tool["name"] for tool in frame["reach"]]
    assert await kind_events(api, session_id, number) == [
        ("message.final", {"text": "Hello", "structured": None}),
        ("usage", {"input_tokens": 8, "output_tokens": None, "cost_usd": 0.75}),
    ]
    assert "message.delta" not in await event_names(api, session_id)
    row = await turn_row(api, session_id, number, ended=True)
    assert (row["inputTokens"], row["outputTokens"], row["costUsd"]) == (8, None, 0.75), row
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_each_event_carries_its_frame_s_id_and_the_usage_its_turn_done_s(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    number = await played(api, session_id, [{"event": "message.final", "data": {"text": "done"}}])
    (written,) = await written_down(engine_home(claude_agent_stack, session_id), "turns", 1)
    framed = [
        (frame["event"], frame.get("frame_id"))
        for frame in await events(api, session_id)
        if frame["turn"] == number and frame["event"] in {"message.final", "usage"}
    ]
    assert [name for name, _ in framed] == ["message.final", "usage"]
    final_seq, usage_seq = (_seq(str(frame_id), written["engine_id"]) for _, frame_id in framed)
    assert final_seq < usage_seq
    assert await kind_events(api, session_id, number) == [
        ("message.final", {"text": "done", "structured": None}),
        ("usage", {"input_tokens": None, "output_tokens": None, "cost_usd": None}),
    ]
    await close(api, session_id)


async def test_a_document_and_an_image_reach_the_engine_as_inbox_paths_with_their_media_type_and_kind(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    png = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]) + b"\x00" * 64
    media = []
    for name, mime, data in [("notes.txt", "text/plain", b"plain notes\n"), ("shot.png", "image/png", png)]:
        body, headers = media_upload(name, mime, data)
        media.append((await api.request_raw("POST", "/api/media", content=body, headers=headers)).json()["data"])
    number = await sent_turn(api, session_id, steps(), attachments=[item["media_id"] for item in media])
    await turn_ended(api, session_id, number)

    (written,) = await written_down(engine_home(claude_agent_stack, session_id), "turns", 1)
    assert written["frame"]["input"]["attachments"] == [
        {"path": f".inbox/{number}/notes.txt", "media_type": "text/plain", "kind": "document"},
        {"path": f".inbox/{number}/shot.png", "media_type": "image/png", "kind": "image"},
    ]
    await close(api, session_id)


async def test_the_engine_s_own_tool_blocks_are_logged_as_its_tool_calls_and_results_in_their_order(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    blocks: list[tuple[str, dict[str, Any]]] = [
        ("tool.call", {"call_id": "toolu_1", "name": "Read", "arguments": {"file_path": "notes.txt"}}),
        ("tool.result", {"call_id": "toolu_1", "name": "Read", "ok": True, "result": "plain notes", "error": None}),
        ("tool.call", {"call_id": "toolu_2", "name": "Bash", "arguments": {"command": "false"}}),
        ("tool.result", {"call_id": "toolu_2", "name": "Bash", "ok": False, "result": None, "error": "exit 1"}),
        ("message.final", {"text": "read it", "structured": None}),
    ]
    number = await played(api, session_id, [{"event": name, "data": data} for name, data in blocks])
    assert await kind_events(api, session_id, number) == [
        *blocks,
        ("usage", {"input_tokens": None, "output_tokens": None, "cost_usd": None}),
    ]
    await close(api, session_id)


async def test_a_structured_reply_is_logged_on_its_final_and_the_output_format_reaches_the_engine(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    schema = {"type": "object", "properties": {"status": {"type": "string"}}, "required": ["status"]}
    output_format = {"type": "json_schema", "schema": schema}
    api, session_id = await playing(claude_agent_stack, uniq, kind_settings={"output_format": output_format})
    final = {"text": "", "structured": {"status": "green"}}
    number = await played(api, session_id, [{"event": "message.final", "data": final}])

    assert (await kind_events(api, session_id, number))[0] == ("message.final", final)
    (handed,) = await written_down(engine_home(claude_agent_stack, session_id), "credentials", 1)
    assert handed["frame"]["options"]["output_format"]["type"] == "json_schema"
    await close(api, session_id)


@pytest.mark.parametrize(
    ("bound", "subtype"), [({"max_turns": 2}, "error_max_turns"), ({"max_budget_usd": 0.5}, "error_max_budget_usd")]
)
async def test_a_turn_ended_at_its_bound_logs_its_answer_then_the_bound_then_its_usage(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], bound: dict[str, Any], subtype: str
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, kind_settings=bound)
    text = f"the turn ended at its bound: {subtype}"
    turn = [
        {"event": "message.final", "data": {"text": "half way"}},
        {"event": "error", "data": {"code": "turn_bound", "message": text}},
        {"figures": {"input_tokens": 40, "output_tokens": 9, "cost_usd": 0.5}},
    ]
    number = await played(api, session_id, turn)

    assert await kind_events(api, session_id, number) == [
        ("message.final", {"text": "half way", "structured": None}),
        ("error", {"code": "turn_bound", "message": text}),
        ("usage", {"input_tokens": 40, "output_tokens": 9, "cost_usd": 0.5}),
    ]
    (handed,) = await written_down(engine_home(claude_agent_stack, session_id), "credentials", 1)
    ((option, value),) = bound.items()
    assert handed["frame"]["options"][option] == value
    await close(api, session_id)


@pytest.mark.parametrize("permission_mode", ["default", "acceptEdits", "plan"])
async def test_the_template_s_agents_servers_and_permission_mode_reach_the_engine_with_the_turn(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], permission_mode: str
) -> None:
    agents = {"reviewer": {"description": "Reviews a change", "prompt": "Review the change."}}
    servers = {"notes": {"type": "http", "url": "https://notes.acme.test/mcp"}}
    settings = {"agents": agents, "mcp_servers": servers, "permission_mode": permission_mode}
    api, session_id = await playing(claude_agent_stack, uniq, kind_settings=settings)
    await played(api, session_id)

    (handed,) = await written_down(engine_home(claude_agent_stack, session_id), "credentials", 1)
    options = handed["frame"]["options"]
    assert (options["agents"], options["mcp_servers"], options["permission_mode"]) == (agents, servers, permission_mode)
    await close(api, session_id)


@pytest.mark.parametrize("text", ["/deploy staging", "/clear"])
async def test_a_slash_command_reaches_the_engine_as_the_person_wrote_it(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], text: str
) -> None:
    commands = {"deploy": "Deploy the change to $ARGUMENTS."}
    api, session_id = await playing(claude_agent_stack, uniq, kind_settings={"slash_commands": commands})
    number = await sent_turn(api, session_id, text)
    await turn_ended(api, session_id, number)

    (written,) = await written_down(engine_home(claude_agent_stack, session_id), "turns", 1)
    assert written["frame"]["input"]["text"] == text
    await close(api, session_id)


async def test_the_connect_s_report_of_a_failed_server_and_plugin_is_logged_in_its_turn_which_goes_on(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    server = "the engine's MCP server notes is failed: connection refused"
    plugin = "the template's plugin notes did not load: plugin.json is not JSON"
    turn = [
        {"event": "error", "data": {"code": "engine_server_failed", "message": server}},
        {"event": "error", "data": {"code": "plugin_load_failed", "message": plugin}},
        {"event": "message.final", "data": {"text": "done without them"}},
    ]
    number = await played(api, session_id, turn)

    assert await kind_events(api, session_id, number) == [
        ("error", {"code": "engine_server_failed", "message": server}),
        ("error", {"code": "plugin_load_failed", "message": plugin}),
        ("message.final", {"text": "done without them", "structured": None}),
        ("usage", {"input_tokens": None, "output_tokens": None, "cost_usd": None}),
    ]
    await state(api, session_id, "idle")
    await close(api, session_id)


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("resume_failed", "No conversation found with session ID: acme"),
        ("engine_result_error", "the engine ended the turn with error_during_execution"),
        ("turn_timeout", "the turn ran longer than TAI_AGENTS_CLAUDE_TURN_TIMEOUT_SECONDS (3600); it was stopped"),
    ],
)
async def test_a_turn_s_error_is_logged_with_its_whole_text_and_the_turn_ends_with_its_usage(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], code: str, message: str
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    turn = [
        {"event": "error", "data": {"code": code, "message": message}},
        {"figures": {"input_tokens": 1, "output_tokens": 0, "cost_usd": 0.0}},
    ]
    number = await played(api, session_id, turn)

    assert await kind_events(api, session_id, number) == [
        ("error", {"code": code, "message": message}),
        ("usage", {"input_tokens": 1, "output_tokens": 0, "cost_usd": 0.0}),
    ]
    await state(api, session_id, "idle")
    assert "session.failed" not in await event_names(api, session_id)
    await close(api, session_id)
