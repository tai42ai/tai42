"""The JSON frames the Claude Code binary of the pinned Agent SDK writes on its stdout, as a test scripts them.

Each holds the members the SDK reads and those a reader of a message's raw ``data`` needs, named as the binary
names them. ``uuid`` and ``session_id`` are the process's to stamp; a frame that names one keeps its own. A member
a case needs beside these is added with ``|``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

Frame = dict[str, Any]

MODEL = "claude-opus-5-5"


# --- Content blocks -------------------------------------------------------------------------


def text(value: str) -> Frame:
    return {"type": "text", "text": value}


def tool_use(tool_use_id: str, name: str, tool_input: Mapping[str, Any]) -> Frame:
    return {"type": "tool_use", "id": tool_use_id, "name": name, "input": dict(tool_input)}


def agent_call(tool_use_id: str, *, name: str = "Agent", by: str | None = None) -> Frame:
    """The model's call that starts an agent, or resumes one by ``SendMessage``; ``by`` the caller's own launch."""
    return assistant(tool_use(tool_use_id, name, {}), parent_tool_use_id=by)


# --- A turn's messages ----------------------------------------------------------------------


def echo(uuid: str, content: str, *, origin: Mapping[str, Any] | None = None) -> Frame:
    """A user row replayed on the stream, the caller's own or one the binary queued itself."""
    frame = {
        "type": "user",
        "message": {"role": "user", "content": content},
        "parent_tool_use_id": None,
        "uuid": uuid,
        "isReplay": True,
    }
    return frame if origin is None else frame | {"origin": dict(origin)}


def assistant(*blocks: Frame, parent_tool_use_id: str | None = None, uuids: Iterable[str] = ()) -> Frame:
    message = {"role": "assistant", "type": "message", "model": MODEL, "content": list(blocks), "stop_reason": None}
    return {"type": "assistant", "message": message, "parent_tool_use_id": parent_tool_use_id} | _took_in(uuids)


def tool_result(
    tool_use_id: str,
    content: str | list[Frame],
    *,
    is_error: bool = False,
    parent_tool_use_id: str | None = None,
) -> Frame:
    block = {"type": "tool_result", "tool_use_id": tool_use_id, "content": content, "is_error": is_error}
    return {
        "type": "user",
        "message": {"role": "user", "content": [block]},
        "parent_tool_use_id": parent_tool_use_id,
    }


def interrupted_note() -> Frame:
    """The user row the binary adds to a turn an interrupt aborted."""
    return {
        "type": "user",
        "message": {"role": "user", "content": [text("[Request interrupted by user]")]},
        "parent_tool_use_id": None,
    }


def stream_event(event: Mapping[str, Any], *, parent_tool_use_id: str | None = None) -> Frame:
    return {"type": "stream_event", "event": dict(event), "parent_tool_use_id": parent_tool_use_id}


def text_delta(value: str, *, parent_tool_use_id: str | None = None) -> Frame:
    event = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": value}}
    return stream_event(event, parent_tool_use_id=parent_tool_use_id)


def thinking_delta(value: str, *, parent_tool_use_id: str | None = None) -> Frame:
    event = {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": value}}
    return stream_event(event, parent_tool_use_id=parent_tool_use_id)


def result(
    *uuids: str,
    text: str = "done",
    total_cost_usd: float = 0.00012,
    input_tokens: int = 5,
    output_tokens: int = 2,
    origin: Mapping[str, Any] | None = None,
) -> Frame:
    """A turn that completed, which took in the messages of ``uuids``."""
    frame = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": text,
        "stop_reason": "end_turn",
        "terminal_reason": "completed",
        "num_turns": 1,
        "duration_ms": 67,
        "duration_api_ms": 50,
        "total_cost_usd": total_cost_usd,
        "usage": _usage(input_tokens, output_tokens),
        "permission_denials": [],
    }
    return frame | _took_in(uuids) | ({} if origin is None else {"origin": dict(origin)})


def error_result(
    *uuids: str,
    subtype: str,
    errors: Iterable[str],
    terminal_reason: str | None = None,
    total_cost_usd: float = 0,
) -> Frame:
    """A turn, or a start, that ended on an error of the binary's own: it carries ``errors`` and no ``result``."""
    frame = {
        "type": "result",
        "subtype": subtype,
        "is_error": True,
        "errors": list(errors),
        "stop_reason": None,
        "num_turns": 0,
        "duration_ms": 0,
        "duration_api_ms": 0,
        "total_cost_usd": total_cost_usd,
        "usage": _usage(0, 0),
        "permission_denials": [],
    }
    return frame | _took_in(uuids) | ({} if terminal_reason is None else {"terminal_reason": terminal_reason})


def interrupted_result(*uuids: str) -> Frame:
    """The result of a turn an interrupt aborted while the model was answering."""
    note = "[ede_diagnostic] result_type=user last_content_type=n/a stop_reason=null"
    return error_result(*uuids, subtype="error_during_execution", errors=[note], terminal_reason="aborted_streaming")


def _usage(input_tokens: int, output_tokens: int) -> Frame:
    return {
        "input_tokens": input_tokens,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "output_tokens": output_tokens,
    }


def _took_in(uuids: Iterable[str]) -> Frame:
    """The messages a turn took in, its last one named alone as well; a turn that took none in names none."""
    taken = list(uuids)
    return {"user_message_uuid": taken[-1], "user_message_uuids": taken} if taken else {}


# --- The process's state and its tasks ------------------------------------------------------


def init(*mcp_servers: Mapping[str, Any]) -> Frame:
    """The report of what a connect loaded, written once a message was sent."""
    return {
        "type": "system",
        "subtype": "init",
        "mcp_servers": [dict(server) for server in mcp_servers],
        "model": MODEL,
        "permissionMode": "default",
        "plugins": [],
    }


def state_changed(state: str) -> Frame:
    return {"type": "system", "subtype": "session_state_changed", "state": state}


def conversation_reset(new_conversation_id: str) -> Frame:
    """The person's ``/clear``: ``session_id`` is the cleared conversation's, the next ``init`` names the new one."""
    return {
        "type": "conversation_reset",
        "new_conversation_id": new_conversation_id,
        "uuid": new_conversation_id,
        "trigger": "clear",
    }


def task_started(
    task_id: str,
    *,
    run_id: str,
    tool_use_id: str,
    description: str = "helper",
    task_type: str = "local_agent",
    is_backgrounded: bool = True,
    spawn_depth: int = 1,
    parent_task_id: str | None = None,
) -> Frame:
    frame = {
        "type": "system",
        "subtype": "task_started",
        "task_id": task_id,
        "run_id": run_id,
        "tool_use_id": tool_use_id,
        "description": description,
        "task_type": task_type,
        "is_backgrounded": is_backgrounded,
        "spawn_depth": spawn_depth,
    }
    return frame if parent_task_id is None else frame | {"parent_task_id": parent_task_id}


def task_progress(task_id: str, *, run_id: str, tool_use_id: str, description: str = "helper") -> Frame:
    return {
        "type": "system",
        "subtype": "task_progress",
        "task_id": task_id,
        "run_id": run_id,
        "tool_use_id": tool_use_id,
        "description": description,
        "usage": {"total_tokens": 7, "tool_uses": 1, "duration_ms": 112},
    }


def task_updated(task_id: str, *, run_id: str, patch: Mapping[str, Any]) -> Frame:
    return {
        "type": "system",
        "subtype": "task_updated",
        "task_id": task_id,
        "run_id": run_id,
        "patch": dict(patch),
    }


def task_notification(
    task_id: str,
    *,
    run_id: str,
    tool_use_id: str,
    status: str = "completed",
    summary: str = "done",
    output_file: str = "",
    summary_is_report: bool = True,
) -> Frame:
    return {
        "type": "system",
        "subtype": "task_notification",
        "task_id": task_id,
        "run_id": run_id,
        "tool_use_id": tool_use_id,
        "status": status,
        "output_file": output_file,
        "summary": summary,
        "summary_is_report": summary_is_report,
        "usage": {"total_tokens": 7, "tool_uses": 1, "duration_ms": 249},
    }


def bridge_state(state: str, *, detail: str) -> Frame:
    """Where Remote Control stands."""
    return {"type": "system", "subtype": "bridge_state", "state": state, "detail": detail}


def command_lifecycle(command_uuid: str, state: str) -> Frame:
    """A queued message's step, a type the SDK gives its callers no message for."""
    return {"type": "command_lifecycle", "command_uuid": command_uuid, "state": state}
