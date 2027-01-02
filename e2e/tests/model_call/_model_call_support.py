"""What every test of the model-call set shares: a call on its route, in JSON and as a stream, what the scripted
model was sent, and a model call's runs-index row.

A bare-name sibling module (the suite's convention).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Any

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.runs_index import listed
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.sse import sse_frames
from tai42_e2e_waiting import wait_absent_async, wait_for_async

MODEL_CALL_ROUTE = "/api/model-call"
MODEL_CALL_TOOL = "model_call"

#: The header a caller asks for the run's events with.
STREAM_ACCEPT = {"Accept": "text/event-stream"}

#: The ``llm_kwargs`` of a model that declares no native structured output, so a ``response_format`` binds a tool.
TOOL_TIER_MODEL = {"model": "e2e-scripted"}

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


async def left_at(api: ApiClient, body: dict[str, Any], frame: str) -> None:
    """Stream ``body``'s call and leave the stream once ``frame`` arrives."""
    async with api.post_stream(MODEL_CALL_ROUTE, json=body, headers=STREAM_ACCEPT, timeout=CALL_TIMEOUT) as response:
        assert response.status_code == 200
        async for raw in sse_frames(response):
            if named_frame(raw)[0] == frame:
                return
    raise AssertionError(f"the stream ended before {frame}")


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


def tool_blocks(message: dict[str, Any]) -> list[Any]:
    """A message's content as the model was sent it, block by block: a text block as its text, or as its JSON
    where the text is a JSON object; an image block as ``("image", <url>)``; a file block as ``("file", <data>)``.
    """
    content = message.get("content")
    if isinstance(content, str):
        return [_text_or_json(content)]
    blocks: list[Any] = []
    for part in content or []:
        if part["type"] == "text":
            blocks.append(_text_or_json(part["text"]))
        elif part["type"] == "image_url":
            blocks.append(("image", part["image_url"]["url"]))
        else:
            blocks.append(("file", part["file"]["file_data"]))
    return blocks


def tool_result_blocks(llm_stub: LlmStub) -> list[Any]:
    """The last tool result of the last model request, block by block as :func:`tool_blocks` gives them, each image and
    file in its place.

    The chat-completions API takes text alone in a tool message: an image or a file is named there by its number and
    follows, under that number, in the user message after the results. Asserts that this is what was sent.
    """
    sent = sent_messages(llm_stub)
    at = max(index for index, message in enumerate(sent) if message["role"] == "tool")
    follow = sent[at + 1 :]
    assert [message["role"] for message in follow] in ([], ["user"]), follow
    after = [block for message in follow for block in tool_blocks(message)]
    files = after[1::2]
    assert after[::2] == [f"[attachment {number} of the tool results]" for number in range(1, len(files) + 1)], after
    blocks = tool_blocks(sent[at])
    assert not [block for block in blocks if isinstance(block, tuple)], blocks
    for number, file in enumerate(files, start=1):
        blocks[blocks.index(f"[attachment {number}, in the next user message]")] = file
    return blocks


def _text_or_json(text: str) -> Any:
    try:
        decoded = json.loads(text)
    except ValueError:
        return text
    return decoded if isinstance(decoded, dict) else text


def last_tool_message(llm_stub: LlmStub) -> dict[str, Any]:
    """The last tool message of the last model request the scripted stub recorded."""
    return [message for message in sent_messages(llm_stub) if message["role"] == "tool"][-1]


async def registered_preset(
    api: ApiClient, name: str, base_tool: str, fixed_kwargs: dict[str, Any], description: str = "a fixture preset"
) -> str:
    """Register the preset ``name`` over ``base_tool`` with ``fixed_kwargs`` and answer its name."""
    await api.post(
        "/api/presets",
        json={"name": name, "base_tool": base_tool, "description": description, "fixed_kwargs": fixed_kwargs},
    )
    return name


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


async def never_asked_again(llm_stub: LlmStub) -> None:
    """Watch the model past the five seconds the run's tool sleeps, where a run left going would ask again."""

    async def asked_again() -> bool:
        return len(llm_stub.requests) > 1

    await wait_absent_async(asked_again, window=6, message="the ended run asked the model again")
    assert len(llm_stub.requests) == 1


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
    "STREAM_ACCEPT",
    "TOOL_TIER_MODEL",
    "called",
    "ended_row",
    "holds",
    "image_urls",
    "last_tool_message",
    "left_at",
    "message_text",
    "model_call_rows",
    "named_frame",
    "new_ended_row",
    "refused",
    "registered_preset",
    "seen_runs",
    "sent_messages",
    "slug",
    "streamed",
    "text_input",
    "tool_blocks",
    "tool_messages",
    "tool_result_blocks",
]
