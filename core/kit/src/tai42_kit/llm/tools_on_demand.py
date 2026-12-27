"""Tools on demand: a model reads the definition of a reach tool only once it searched for it.

Every model request of the loop carries the same tools: in the place of the reach's handles, which stay
bound to the graph, the loop's own two, ``tool_search`` and ``call_tool``, and every other tool of the
request as it came. So what a provider caches of a request's front holds however many tools the model
finds. The reach is its ``list`` form's answer at the middleware's start: ``tool_search`` answers only
those tools, whatever else the ``search`` form finds, so every tool it answers has a handle. The prompt
block lists every tool of the reach by name and one line; ``tool_search`` answers a found tool's
definition as text, and the model calls it through ``call_tool``.

``call_tool`` is the wire form of a reach tool's call, and only that: an answer's ``call_tool`` call that
names a tool of the reach becomes a call of that tool, under the same id, before the loop sees it, and
each request carries the history's calls of the reach's tools as ``call_tool`` calls again, and their
results under that name too. The history itself keeps the tools' own names. A message's content is left as
its provider wrote it: an adapter that sends a call from there sends it in the form the model wrote. A
``call_tool`` call that names no tool of the reach, or whose arguments are no JSON object written as text,
runs ``call_tool`` itself, the tool's error.

A call's arguments travel as the JSON text of an object: every provider's tool schema takes a required
string in every mode, and an object that declares no properties is not carried by all.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from typing import Any

from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, AnyMessage, ToolCall, ToolMessage
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from tai42_contract.agent_kinds import RuntimeRefused
from tai42_contract.agent_kinds.runtime import BridgeTool, BridgeToolDefinition, ToolReach

from tai42_kit.llm.platform_tools import check_unique_tool_names
from tai42_kit.utils.lc.open_arguments_tool import OpenArgumentsTool

__all__ = [
    "CALL_TOOL_DESCRIPTION",
    "CALL_TOOL_NAME",
    "TOOLS_ON_DEMAND_PROMPT",
    "TOOL_SEARCH_DESCRIPTION",
    "TOOL_SEARCH_NAME",
    "ToolsOnDemandMiddleware",
]

#: The names of the two tools the middleware binds, among the names a loop binds.
TOOL_SEARCH_NAME = "tool_search"
CALL_TOOL_NAME = "call_tool"

#: ``tool_search``'s description, as the model reads it.
TOOL_SEARCH_DESCRIPTION = (
    "Find tools by what they do, or by name. Returns up to max_results tools, each with its name, a one-line "
    "description and its arguments, so you can call them with call_tool from your next step."
)

#: ``call_tool``'s description, as the model reads it.
CALL_TOOL_DESCRIPTION = (
    "Call a tool by its name with its arguments, as the definition tool_search returned gives them: a JSON object, "
    "written as text."
)

#: The prompt block's text, before its one line per tool of the reach.
TOOLS_ON_DEMAND_PROMPT = (
    "The tools below are listed by name and one line only. Before you call one, load it: call `tool_search` "
    "with a few words, or with the tool's name; it returns the name, a one-line description and the arguments of "
    "each tool it finds. Call a loaded tool with `call_tool`, giving its name and its arguments as its definition "
    "says, the arguments as a JSON object written as text."
)

_CALL_TOOL_ARGUMENTS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "arguments": {"type": "string", "description": "The tool's arguments: a JSON object, written as text."},
    },
    "required": ["name", "arguments"],
}


def _with_calls[MessageT](message: MessageT, rewrite: Callable[[ToolCall], ToolCall]) -> MessageT:
    """``message`` with each of its tool calls as ``rewrite`` gives it; itself where that changes none."""
    if not isinstance(message, AIMessage):
        return message
    calls = [rewrite(call) for call in message.tool_calls]
    if all(new is old for new, old in zip(calls, message.tool_calls, strict=True)):
        return message
    return message.model_copy(update={"tool_calls": calls})


def _arguments(given: Any) -> dict[str, Any] | None:
    """The object whose JSON text ``given`` is; ``None`` where it is none's."""
    try:
        read = json.loads(given) if isinstance(given, str) else None
    except ValueError:
        return None
    return read if isinstance(read, dict) else None


class ToolsOnDemandMiddleware(AgentMiddleware[AgentState[Any], Any, Any]):
    """Defers every tool of a reach behind ``tool_search`` and ``call_tool``; build it with :meth:`start`."""

    def __init__(self, reach: ToolReach, entries: Sequence[BridgeTool], *, search_max_results: int) -> None:
        """Defer the tools ``entries`` lists, read from ``reach``; ``search_max_results`` bounds ``tool_search``."""
        super().__init__()
        self._reach = reach
        self._entries = tuple(entries)
        self._names = frozenset(entry.name for entry in self._entries)
        self._search_max_results = search_max_results
        self._definitions: dict[str, BridgeToolDefinition] = {}
        self.tools: list[BaseTool] = [self._tool_search(), self._call_tool()] if self._entries else []

    @classmethod
    async def start(cls, reach: ToolReach, *, search_max_results: int) -> ToolsOnDemandMiddleware:
        """The middleware over ``reach``'s tools as its ``list`` form gives them now.

        A reach tool named ``tool_search`` or ``call_tool``, or a name the reach lists twice, raises
        :class:`~tai42_kit.llm.platform_tools.DuplicateToolNameError`.
        """
        entries = await reach.list()
        if entries:
            check_unique_tool_names([*(entry.name for entry in entries), TOOL_SEARCH_NAME, CALL_TOOL_NAME])
        return cls(reach, entries, search_max_results=search_max_results)

    def check_handles(self, handles: Sequence[BaseTool]) -> None:
        """Raise :class:`ValueError` naming every tool of the reach that none of ``handles`` binds by name."""
        bound = {handle.name for handle in handles}
        unbound = [entry.name for entry in self._entries if entry.name not in bound]
        if unbound:
            raise ValueError(f"the reach's tools {', '.join(unbound)} have no handle among the loop's tools")

    @property
    def prompt_block(self) -> str | None:
        """The block the system prompt gains: the text, then ``- <name>: <description>`` per tool; none for no tools."""
        if not self._entries:
            return None
        lines = [f"- {entry.name}: {entry.description}" for entry in self._entries]
        return "\n".join([TOOLS_ON_DEMAND_PROMPT, *lines])

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        """Leave the reach's handles out of the request, and carry its tools' calls and results in their wire form."""
        if not self._entries:
            return await handler(request)
        tools = [tool for tool in request.tools if not (isinstance(tool, BaseTool) and tool.name in self._names)]
        messages = [self._message_to_wire(message) for message in request.messages]
        response = await handler(request.override(tools=tools, messages=messages))
        return replace(response, result=[_with_calls(message, self._from_wire) for message in response.result])

    def _message_to_wire(self, message: AnyMessage) -> AnyMessage:
        """``message`` with its reach calls, or the result of one, in their wire form; itself where it has none."""
        if isinstance(message, ToolMessage) and message.name in self._names:
            return message.model_copy(update={"name": CALL_TOOL_NAME})
        return _with_calls(message, self._to_wire)

    def _to_wire(self, call: ToolCall) -> ToolCall:
        """A call of a tool of the reach as the ``call_tool`` call the model makes it by; any other as it is."""
        if call["name"] not in self._names:
            return call
        arguments = json.dumps(call["args"], ensure_ascii=False)
        return {**call, "name": CALL_TOOL_NAME, "args": {"name": call["name"], "arguments": arguments}}

    def _from_wire(self, call: ToolCall) -> ToolCall:
        """A ``call_tool`` call of a tool of the reach as the call of that tool; any other as it is."""
        if call["name"] != CALL_TOOL_NAME:
            return call
        name, arguments = call["args"].get("name"), _arguments(call["args"].get("arguments"))
        if not isinstance(name, str) or name not in self._names or arguments is None:
            return call
        return {**call, "name": name, "args": arguments}

    async def _definition(self, name: str) -> BridgeToolDefinition:
        """``name``'s definition, read through ``describe`` once per middleware."""
        if name not in self._definitions:
            self._definitions[name] = await self._reach.describe(name)
        return self._definitions[name]

    def _tool_search(self) -> StructuredTool:
        async def tool_search(query: str, max_results: int | None = None) -> str:
            if not query:
                raise ToolException("query is empty")
            count = self._search_max_results if max_results is None else max_results
            if count > self._search_max_results:
                raise ToolException(f"max_results is above the bound ({self._search_max_results})")
            try:
                found = [entry.name for entry in await self._reach.search(query, count) if entry.name in self._names]
                definitions = [await self._definition(name) for name in found]
            except RuntimeRefused as refusal:
                raise ToolException(str(refusal)) from refusal
            answer = [
                {"name": item.name, "description": item.description, "input_schema": item.input_schema}
                for item in definitions
            ]
            return json.dumps(answer, ensure_ascii=False)

        return StructuredTool.from_function(
            coroutine=tool_search, name=TOOL_SEARCH_NAME, description=TOOL_SEARCH_DESCRIPTION
        )

    def _call_tool(self) -> StructuredTool:
        async def call_tool(**given: Any) -> str:
            name = given.get("name")
            if isinstance(name, str) and name not in self._names:
                try:
                    await self._reach.describe(name)
                except RuntimeRefused as refusal:
                    raise ToolException(str(refusal)) from refusal
            raise ToolException(
                "call_tool takes the name of a listed tool and its arguments as a JSON object, written as text"
            )

        return OpenArgumentsTool(
            name=CALL_TOOL_NAME,
            description=CALL_TOOL_DESCRIPTION,
            args_schema=_CALL_TOOL_ARGUMENTS,
            coroutine=call_tool,
        )
