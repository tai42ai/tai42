"""Agents whose ``ToolInput`` declares a tool call on its own fields: on the whole field's type, and inside it."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, Field
from tai42_contract.app import tai42_app
from tai42_contract.tools import ToolKwargsOf
from tests.agent._memoryless import MemorylessTestAgent


class _CallInput(BaseModel):
    tool: str | None = None
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] = Field(default_factory=dict)


@tai42_app.agents.agent("call_agent")
class CallAgent(MemorylessTestAgent):
    tool_name = "call_agent"
    tool_description = "An agent that calls the tool its input names."
    ToolInput = _CallInput

    async def run(self, **_: Any) -> str:
        return "ok"


class _MarkedInUnionInput(BaseModel):
    tool: str | None = None
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] | None = None


@tai42_app.agents.agent("call_marked_in_union_agent")
class CallMarkedInUnionAgent(MemorylessTestAgent):
    tool_name = "call_marked_in_union_agent"
    tool_description = "An agent whose input marks its kwargs inside their type."
    ToolInput = _MarkedInUnionInput

    async def run(self, **_: Any) -> str:
        return "ok"
