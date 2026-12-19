"""What every test of the model-call set shares: a call on its route, in JSON and as a stream, what the scripted
model was sent, and a model call's runs-index row.

A bare-name sibling module (the suite's convention).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.runs_index import listed
from tai42_e2e.session_driving import SESSION_DEADLINE
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.sse import sse_frames
from tai42_e2e.waiting import wait_for_async

MODEL_CALL_ROUTE = "/api/model-call"
MODEL_CALL_TOOL = "model_call"

#: The set drives the scripted stub, the ``llm`` mock leg; the real leg runs under ``TAI_E2E_REAL``.
SCRIPTED_MODEL = pytest.mark.skipif(
    HarnessSettings().is_real("llm"),
    reason="scripted llm_stub is the 'llm' mock leg; the real leg runs under TAI_E2E_REAL",
)

#: The header a caller asks for the run's events with.
STREAM_ACCEPT = {"Accept": "text/event-stream"}

#: A call's synchronous wait on its route, past the scripted model's few requests.
CALL_TIMEOUT = 60.0


async def called(api: ApiClient, body: dict[str, Any]) -> dict[str, Any]:
    """The JSON form's object of a model call on its route, answered ``200``."""
    return await api.post(MODEL_CALL_ROUTE, json=body, timeout=CALL_TIMEOUT)


async def refused(api: ApiClient, body: dict[str, Any]) -> tuple[int, str]:
    """The status and the error text a model call on its route is refused with."""
    response = await api.request_raw("POST", MODEL_CALL_ROUTE, json=body, timeout=CALL_TIMEOUT)
    assert response.status_code != 200, response.text
    return response.status_code, response.json()["error"]


def named_frame(raw: str) -> tuple[str, Any]:
    """One frame of a model call's stream as ``(event, data)``."""
    fields = dict(line.split(": ", 1) for line in raw.splitlines())
    return fields["event"], json.loads(fields["data"])


async def streamed(api: ApiClient, body: dict[str, Any]) -> list[tuple[str, Any]]:
    """Every frame of a model call's stream on its route, ``(event, data)``, in order, to its end."""
    async with api.post_stream(MODEL_CALL_ROUTE, json=body, headers=STREAM_ACCEPT, timeout=CALL_TIMEOUT) as response:
        assert response.status_code == 200, await response.aread()
        return [named_frame(raw) async for raw in sse_frames(response)]


def text_input(text: str) -> dict[str, Any]:
    """A call's ``input`` of ``text`` alone."""
    return {"text": text}


def message_text(message: dict[str, Any]) -> str:
    """The text of a chat-completions message the model was sent: its string content or its text parts, joined."""
    content = message.get("content")
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "\n".join(part["text"] for part in content if part.get("type") == "text")


def image_urls(message: dict[str, Any]) -> list[str]:
    """The URLs of the image parts of a chat-completions message the model was sent."""
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [part["image_url"]["url"] for part in content if part.get("type") == "image_url"]


def sent_messages(llm_stub: LlmStub, index: int = -1) -> list[dict[str, Any]]:
    """The messages of the ``index``-th model request the scripted stub recorded."""
    return llm_stub.requests[index]["messages"]


def holds(messages: Iterable[dict[str, Any]], text: str) -> bool:
    """Whether any message of ``messages`` carries ``text``."""
    return any(text in message_text(message) for message in messages)


def tool_messages(messages: Iterable[dict[str, Any]]) -> list[str]:
    """The texts of the tool results among ``messages``, in order."""
    return [message_text(message) for message in messages if message["role"] == "tool"]


async def model_call_rows(api: ApiClient) -> list[dict[str, Any]]:
    """The runs-index rows of model calls ``api``'s caller lists."""
    return [row for row in await listed(api) if row["kind"] == "model-call"]


async def ended_row(api: ApiClient, run_id: str) -> dict[str, Any]:
    """The row ``run_id`` names, once it records the run's end."""

    async def ended() -> dict[str, Any] | None:
        rows = [row for row in await listed(api) if row.get("runId") == run_id and row.get("endedAt")]
        return rows[0] if rows else None

    return await wait_for_async(ended, deadline=SESSION_DEADLINE, message=f"run {run_id} never ended")


async def new_ended_row(api: ApiClient, seen: set[str], door: str) -> dict[str, Any]:
    """The first model call's row on ``door`` whose run is not in ``seen``, once it records the run's end."""

    async def ended() -> dict[str, Any] | None:
        rows = [
            row
            for row in await model_call_rows(api)
            if row["door"] == door and row.get("runId") not in seen and row.get("endedAt")
        ]
        return rows[0] if rows else None

    return await wait_for_async(ended, deadline=SESSION_DEADLINE, message=f"no new model call ended on {door}")


async def seen_runs(api: ApiClient) -> set[str]:
    """The run ids of every model call ``api``'s caller lists now."""
    return {row["runId"] for row in await model_call_rows(api) if row.get("runId")}


def slug(uniq: Callable[[str], str], prefix: str) -> str:
    """A unique name usable where a route, topic or mount name is: no ``_``."""
    return uniq(prefix).replace("_", "-")


__all__ = [
    "CALL_TIMEOUT",
    "MODEL_CALL_ROUTE",
    "MODEL_CALL_TOOL",
    "SCRIPTED_MODEL",
    "STREAM_ACCEPT",
    "called",
    "ended_row",
    "holds",
    "image_urls",
    "message_text",
    "model_call_rows",
    "named_frame",
    "new_ended_row",
    "refused",
    "seen_runs",
    "sent_messages",
    "slug",
    "streamed",
    "text_input",
    "tool_messages",
]
