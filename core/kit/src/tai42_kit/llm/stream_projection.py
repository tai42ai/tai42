"""The one projection of a model loop's stream onto the run events a person reads.

It reads the library's ``astream(..., stream_mode=["updates", "messages"])`` items:

* ``reasoning.delta {text}`` and ``message.delta {text}`` from the ``model`` node's answers as
  they stream, their ``reasoning`` and ``text`` content blocks;
* ``tool.call {call_id, name, arguments}`` for each tool call of the ``model`` node's answer, and
  ``tool.result {call_id, name, ok, result | error}`` for each tool message the ``tools`` node writes;
* ``message.final {text, structured?}`` once the stream ends, from the last model answer and the
  structured response, unless the run stopped on an interrupt or ended on its tools' results.

Each event carries the id of the message it was read from. The structured-output tools the rail
binds are no tool's call, so neither their calls nor their tool messages are an event. A write of
any other node shapes the history and is no event; a ``model`` write may restate the history
before its answer, so its answer is the last model message it writes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Iterator
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Overwrite

__all__ = ["MODEL_NODE", "TOOLS_NODE", "LoopEvent", "LoopEventName", "project_loop_stream"]

LoopEventName = Literal["reasoning.delta", "message.delta", "tool.call", "tool.result", "message.final"]

#: The names the library's agent graph gives its model step and its tool step.
MODEL_NODE = "model"
TOOLS_NODE = "tools"
_INTERRUPT_KEY = "__interrupt__"


@dataclass(frozen=True)
class LoopEvent:
    """One event of a loop's run: its name, its data, and the id of the message it was read from."""

    name: LoopEventName
    data: dict[str, Any]
    message_id: str | None


def _chunk_events(chunk: Any) -> Iterator[LoopEvent]:
    """The delta events of a ``messages`` item: ``(message, metadata)``.

    The message is a chunk of a streamed answer, or the whole answer of a model that does not
    stream. Only the ``model`` node's answers are the loop's; the answer of a model another node
    calls is none. An item that is not such a pair raises ``ValueError``.
    """
    if not (isinstance(chunk, tuple) and len(chunk) == 2 and isinstance(chunk[1], dict)):
        raise ValueError(f"a messages stream item is not a (message, metadata) pair: {chunk!r}")
    message, metadata = chunk
    if metadata.get("langgraph_node") != MODEL_NODE or not isinstance(message, AIMessage):
        return
    for block in message.content_blocks:
        if block["type"] == "reasoning" and (reasoning := block.get("reasoning")):
            yield LoopEvent("reasoning.delta", {"text": reasoning}, message.id)
        elif block["type"] == "text" and block["text"]:
            yield LoopEvent("message.delta", {"text": block["text"]}, message.id)


def _node_writes(chunk: Any) -> tuple[list[tuple[str, dict[str, Any]]], bool]:
    """The ``(node, write)`` pairs of an ``updates`` item, ``{node: write, ...}``, and whether it reports an interrupt.

    A node's write is a mapping, a list of mappings, or ``None`` for none. Any other shape raises
    ``ValueError``.
    """
    if not isinstance(chunk, dict):
        raise ValueError(  # noqa: TRY004 - the callers' one error for an item of another shape than the stream's
            f"an updates stream item is not a node->write mapping: {chunk!r}"
        )
    writes: list[tuple[str, dict[str, Any]]] = []
    for node, write in chunk.items():
        if node == _INTERRUPT_KEY:
            continue
        for one in write if isinstance(write, list) else [write]:
            if one is None:
                continue
            if not isinstance(one, dict):
                raise ValueError(  # noqa: TRY004 - a write of another shape is the stream's fault, as its item's is
                    f"the updates stream write of node {node!r} is not a mapping: {one!r}"
                )
            writes.append((node, one))
    return writes, _INTERRUPT_KEY in chunk


class _Projection:
    """What a projection keeps over the stream: the last model answer, the structured response, how it ended."""

    def __init__(self, structured_tool_names: Collection[str]) -> None:
        self.structured_tool_names = frozenset(structured_tool_names)
        self.last_answer: AIMessage | None = None
        self.structured: Any = None
        self.interrupted = False
        self.ended_on_tools = False

    def write_events(self, node: str, write: dict[str, Any]) -> Iterator[LoopEvent]:
        messages = write.get("messages") or []
        if isinstance(messages, Overwrite):
            messages = messages.value
        if node == MODEL_NODE:
            if write.get("structured_response") is not None:
                self.structured = write["structured_response"]
            answer = next((message for message in reversed(messages) if isinstance(message, AIMessage)), None)
            if answer is not None:
                self.last_answer = answer
                self.ended_on_tools = False
                yield from self._call_events(answer)
        elif node == TOOLS_NODE:
            for message in messages:
                if isinstance(message, ToolMessage):
                    self.ended_on_tools = True
                    yield _result_event(message)

    def _call_events(self, answer: AIMessage) -> Iterator[LoopEvent]:
        for call in answer.tool_calls:
            if call["name"] in self.structured_tool_names:
                continue
            data = {"call_id": call["id"], "name": call["name"], "arguments": call["args"]}
            yield LoopEvent("tool.call", data, answer.id)

    def final_events(self) -> Iterator[LoopEvent]:
        if self.interrupted or self.last_answer is None:
            return
        # A structured answer may share its step with a tool, whose result then comes after it.
        if self.ended_on_tools and self.structured is None:
            return
        data: dict[str, Any] = {"text": self.last_answer.text}
        if self.structured is not None:
            data["structured"] = self.structured
        yield LoopEvent("message.final", data, self.last_answer.id)


def _result_event(message: ToolMessage) -> LoopEvent:
    data: dict[str, Any] = {"call_id": message.tool_call_id, "name": message.name}
    if message.status == "error":
        data |= {"ok": False, "error": message.text}
    else:
        data |= {"ok": True, "result": message.content}
    return LoopEvent("tool.result", data, message.id)


async def project_loop_stream(
    items: AsyncIterator[Any], *, structured_tool_names: Collection[str] = ()
) -> AsyncIterator[LoopEvent]:
    """The events of a loop's stream ``items``, each ``(mode, chunk)``; ``structured_tool_names`` the rail's tools.

    An item of another shape or mode raises ``ValueError``.
    """
    projection = _Projection(structured_tool_names)
    async for item in items:
        if not (isinstance(item, tuple) and len(item) == 2):
            raise ValueError(f"a loop stream item is not a (mode, chunk) pair: {item!r}")
        mode, chunk = item
        if mode == "messages":
            for event in _chunk_events(chunk):
                yield event
        elif mode == "updates":
            writes, interrupted = _node_writes(chunk)
            projection.interrupted = projection.interrupted or interrupted
            for node, write in writes:
                for event in projection.write_events(node, write):
                    yield event
        else:
            raise ValueError(f"a loop stream item of mode {mode!r} is neither updates nor messages")
    for event in projection.final_events():
        yield event
