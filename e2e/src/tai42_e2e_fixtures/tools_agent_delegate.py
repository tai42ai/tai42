"""A probe agent that hands every run to the real ``tools_agent``, with its own baked tool names added."""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from contextlib import aclosing
from typing import Any, ClassVar, cast

from tai42_contract.agent import AddressedMemory, Agent
from tai42_contract.agent.events import StreamEvent
from tai42_contract.app import tai42_app


class ToolsAgentDelegate(Agent):
    """Runs and streams through the real ``tools_agent``; a subclass names the tools every run carries in
    :attr:`baked_tool_names`, and none are added when it names none."""

    baked_tool_names: ClassVar[Sequence[str]] = ()

    @classmethod
    def addressed_memory(cls, run_kwargs: Mapping[str, Any]) -> AddressedMemory:
        """The memory the delegate ``tools_agent`` reports for the same run kwargs."""
        return type(tai42_app.agents.get_agent("tools_agent")).addressed_memory(run_kwargs)

    async def run(self, **kwargs: Any) -> Any:
        return await self._delegate().run(**self._baked_tools(), **kwargs)

    async def astream(self, **kwargs: Any) -> AsyncIterator[StreamEvent]:
        # A straight passthrough: a park's ``SuspendedFinal`` reaches the door as the delegate emits it.
        delegate = cast("AsyncGenerator[StreamEvent]", self._delegate().astream(**self._baked_tools(), **kwargs))
        async with aclosing(delegate) as events:
            async for event in events:
                yield event

    def _baked_tools(self) -> dict[str, Any]:
        return {"tool_names": list(self.baked_tool_names)} if self.baked_tool_names else {}

    @staticmethod
    def _delegate() -> Agent:
        """The real ``tools_agent`` instance, resolved per call so a reload that re-registers it is picked up."""
        return tai42_app.agents.get_agent("tools_agent")
