"""Op-level oracles for the agents operations.

``list_spec_runnable_agents`` reads the live agent binding through the ``_agents_registry``
seam, renders each agent via the contract-only ``_agent_view`` and filters on the agent's own
``spec_runnable`` marker, never on a hardcoded name.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel
from tests.agent._memoryless import MemorylessTestAgent

from tai42_skeleton.operations import agents as agent_ops


class _Input(BaseModel):
    prompt: str


class _FakeAgent(MemorylessTestAgent):
    tool_name = "faker"
    tool_description = "A fake agent."
    ToolInput = _Input

    async def run(self, **kwargs: Any) -> Any:  # pragma: no cover - unused
        return None


class _RunnableAgent(_FakeAgent):
    spec_runnable = True


class _PlainAgent(_FakeAgent):
    spec_runnable = False


async def test_the_spec_runnable_list_renders_each_agent_s_run_tool_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_ops, "_agents_registry", lambda: {"a": _RunnableAgent()})

    (view,) = (await agent_ops.list_spec_runnable_agents())["items"]

    assert view["input_schema"] == _RunnableAgent.ToolInput.model_json_schema()
    assert (view["tool_name"], view["description"]) == ("faker", "A fake agent.")


async def test_list_spec_runnable_filters_on_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    agents = {"a": _RunnableAgent(), "b": _PlainAgent()}
    monkeypatch.setattr(agent_ops, "_agents_registry", lambda: agents)

    result = await agent_ops.list_spec_runnable_agents()

    assert result["total"] == 1
    assert [item["name"] for item in result["items"]] == ["a"]


async def test_the_spec_runnable_list_is_empty_with_no_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_ops, "_agents_registry", dict)
    assert await agent_ops.list_spec_runnable_agents() == {"items": [], "total": 0}
