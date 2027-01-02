"""The stop after a tool: a run ends, with no further model request, on a step of its caller's stop tools alone."""

from __future__ import annotations

import itertools
from collections.abc import Collection, Sequence
from typing import Any, override

from langchain.agents.middleware import AgentMiddleware, AgentState, hook_config
from langchain_core.messages import AIMessage, AnyMessage, ToolMessage
from langgraph.runtime import Runtime

__all__ = ["StopAfterTools"]


class StopAfterTools(AgentMiddleware):
    """Ends the run on a step that called only tools of ``names``, every one of them answered with no error.

    Any other step goes on to the model, which reads the error or the other tools' results and answers.
    Async.
    """

    def __init__(self, names: Collection[str]) -> None:
        """Stop after the tools of ``names``, as the model calls them."""
        super().__init__()
        self._names = frozenset(names)

    @override
    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state: AgentState[Any], runtime: Runtime[Any]) -> dict[str, Any] | None:
        """End the run where the history ends on such a step."""
        return {"jump_to": "end"} if self._ends_on_a_stop(state["messages"]) else None

    def _ends_on_a_stop(self, history: Sequence[AnyMessage]) -> bool:
        results = list(itertools.takewhile(lambda message: isinstance(message, ToolMessage), reversed(history)))
        if not results or len(history) == len(results):
            return False
        answer = history[-len(results) - 1]
        # A call that did not parse ran nothing: the model is told of it.
        if not isinstance(answer, AIMessage) or answer.invalid_tool_calls:
            return False
        ok = {result.tool_call_id for result in results if isinstance(result, ToolMessage) and result.status != "error"}
        return all(call["name"] in self._names and call["id"] in ok for call in answer.tool_calls)
