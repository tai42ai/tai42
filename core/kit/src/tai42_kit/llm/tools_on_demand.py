"""Tools on demand: a model request carries the full definition of a reach tool only once the model loaded it.

Every tool of the reach stays bound to the graph as its caller's handle; each model request carries,
in the handles' place, the loaded tools' definitions and ``tool_search``, and every other tool of the
request as it came. The reach is its ``list`` form's answer at the middleware's start: ``tool_search``
answers and loads only those tools, whatever else the ``search`` form finds, so every name a request
carries has a handle. The prompt block lists every tool of the reach by name and one line. The loaded
set's names are the private state key ``loaded_tools``, kept with the thread where the loop has one;
at a run's start a loaded name that left the reach leaves the set, and each loaded definition is read
again through ``describe`` before the run's first request carries it.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Any, NotRequired

from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain.agents.middleware.types import ModelRequest, ModelResponse, PrivateStateAttr
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import BaseTool, InjectedToolCallId, StructuredTool, ToolException
from langgraph.runtime import Runtime
from langgraph.types import Command, Overwrite
from tai42_contract.agent_kinds import RuntimeRefused
from tai42_contract.agent_kinds.runtime import BridgeTool, BridgeToolDefinition, ToolReach

from tai42_kit.llm.platform_tools import check_unique_tool_names

__all__ = [
    "TOOLS_ON_DEMAND_PROMPT",
    "TOOL_SEARCH_DESCRIPTION",
    "TOOL_SEARCH_NAME",
    "ToolsOnDemandMiddleware",
    "ToolsOnDemandState",
]

#: The name of the one tool the middleware binds, among the names a loop binds.
TOOL_SEARCH_NAME = "tool_search"

#: ``tool_search``'s description, as the model reads it.
TOOL_SEARCH_DESCRIPTION = (
    "Find tools by what they do, or by name. Returns up to max_results tools with a one-line description "
    "each and loads them, so you can call them from your next step."
)

#: The prompt block's text, before its one line per tool of the reach.
TOOLS_ON_DEMAND_PROMPT = (
    "The tools below are listed by name and one line only. Before you call one, load it: call `tool_search` "
    "with a few words, or with the tool's name, and the tools it finds are loaded for you."
)


def _add_loaded(loaded: list[str], found: list[str]) -> list[str]:
    """``loaded`` with each name of ``found`` it does not hold appended, in order."""
    return [*loaded, *(name for name in dict.fromkeys(found) if name not in loaded)]


class ToolsOnDemandState(AgentState[Any]):
    """The loop's state with the names of the tools the model loaded.

    Two ``tool_search`` calls of one step both add to ``loaded_tools``; the reducer stands last
    among the metadata, where the graph reads a key's reducer.
    """

    loaded_tools: NotRequired[Annotated[list[str], PrivateStateAttr, _add_loaded]]


class ToolsOnDemandMiddleware(AgentMiddleware[ToolsOnDemandState, Any, Any]):
    """Defers every tool of a reach behind ``tool_search``; build it with :meth:`start`."""

    state_schema = ToolsOnDemandState

    def __init__(self, reach: ToolReach, entries: Sequence[BridgeTool], *, search_max_results: int) -> None:
        """Defer the tools ``entries`` lists, read from ``reach``; ``search_max_results`` bounds ``tool_search``."""
        super().__init__()
        self._reach = reach
        self._entries = tuple(entries)
        self._names = frozenset(entry.name for entry in self._entries)
        self._search_max_results = search_max_results
        self._definitions: dict[str, BridgeToolDefinition] = {}
        self.tools: list[BaseTool] = [self._tool_search()] if self._entries else []

    @classmethod
    async def start(cls, reach: ToolReach, *, search_max_results: int) -> ToolsOnDemandMiddleware:
        """The middleware over ``reach``'s tools as its ``list`` form gives them now.

        A reach tool named ``tool_search``, or a name the reach lists twice, raises
        :class:`~tai42_kit.llm.platform_tools.DuplicateToolNameError`.
        """
        entries = await reach.list()
        if entries:
            check_unique_tool_names([*(entry.name for entry in entries), TOOL_SEARCH_NAME])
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

    async def abefore_agent(self, state: ToolsOnDemandState, runtime: Runtime[Any]) -> dict[str, Any] | None:
        """Drop from the loaded set every name that left the reach."""
        loaded = state.get("loaded_tools", [])
        kept = [name for name in loaded if name in self._names]
        if kept == loaded:
            return None
        return {"loaded_tools": Overwrite(kept)}

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage:
        """Carry the loaded definitions in the reach handles' place; every other tool stays as it came."""
        if not self._entries:
            return await handler(request)
        loaded = [await self._definition(name) for name in request.state.get("loaded_tools", [])]
        kept = [tool for tool in request.tools if not (isinstance(tool, BaseTool) and tool.name in self._names)]
        return await handler(request.override(tools=[*kept, *(_definition_tool(item) for item in loaded)]))

    async def _definition(self, name: str) -> BridgeToolDefinition:
        """``name``'s full definition, read through ``describe`` once per middleware."""
        if name not in self._definitions:
            self._definitions[name] = await self._reach.describe(name)
        return self._definitions[name]

    def _tool_search(self) -> StructuredTool:
        async def tool_search(
            query: str,
            tool_call_id: Annotated[str, InjectedToolCallId],
            max_results: int | None = None,
        ) -> Command[Any]:
            if not query:
                raise ToolException("query is empty")
            count = self._search_max_results if max_results is None else max_results
            if count > self._search_max_results:
                raise ToolException(f"max_results is above TAI_TOOLS_SEARCH_MAX_RESULTS ({self._search_max_results})")
            try:
                found = [entry for entry in await self._reach.search(query, count) if entry.name in self._names]
                for entry in found:
                    await self._definition(entry.name)
            except RuntimeRefused as refusal:
                raise ToolException(str(refusal)) from refusal
            answer = json.dumps(
                [{"name": entry.name, "description": entry.description} for entry in found], ensure_ascii=False
            )
            return Command(
                update={
                    "loaded_tools": [entry.name for entry in found],
                    "messages": [ToolMessage(content=answer, tool_call_id=tool_call_id, name=TOOL_SEARCH_NAME)],
                }
            )

        return StructuredTool.from_function(
            coroutine=tool_search, name=TOOL_SEARCH_NAME, description=TOOL_SEARCH_DESCRIPTION
        )


def _definition_tool(definition: BridgeToolDefinition) -> StructuredTool:
    """The tool a request carries for a loaded definition; the graph runs the reach's handle of its name."""
    return StructuredTool(name=definition.name, description=definition.description, args_schema=definition.input_schema)
