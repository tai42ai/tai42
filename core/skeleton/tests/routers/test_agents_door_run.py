"""The agent-run SSE door makes its agent run the outermost run of the request.

A tool the agent calls inside its run is a nested dispatch: a preset it calls applies none of its
own state binding, the same as under every other door that starts a run.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import BaseModel
from tai42_contract.agent.events import MessageFinal
from tai42_contract.app import tai42_app
from tai42_contract.states import StateBinding, StateUpdate
from tai42_contract.template import TemplatedText
from tests.agent._memoryless import MemorylessTestAgent

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.routers import agents as router

from ..tools.test_dispatch_scope_binding import (  # noqa: F401 (autouse fixture)
    _attach,
    _clean_server,
    _FakeStates,
    _register_preset,
)


class _NoFields(BaseModel):
    pass


class _CallsAPreset(MemorylessTestAgent):
    """A neutral agent whose run calls the ``bound`` preset once, then finishes."""

    tool_name = "caller"
    ToolInput = _NoFields

    async def run(self, **_kwargs: Any) -> Any:  # pragma: no cover - astream is overridden
        raise NotImplementedError

    async def astream(self, **_kwargs: Any):
        await app.tools.run_tool("bound", {"x": 1})
        yield MessageFinal(text="done")


def test_a_preset_the_agent_calls_applies_none_of_its_own_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    fake = _FakeStates(record={})

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            binding = StateBinding(
                states=[_attach(updates=[StateUpdate(template_jq="mark", adapter=TemplatedText(content="{v: .ok}"))])]
            )
            await _register_preset("bound", binding, seen)
            queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
            with tai42_app.bound(app):
                await router._produce(_CallsAPreset(), {}, queue, target_name="caller", subject=None, caller_key=None)
            items = [queue.get_nowait() for _ in range(queue.qsize())]
            assert ("event", MessageFinal(text="done")) in items
            assert "injected" in seen  # the preset ran
            assert fake.applies == []

    asyncio.run(run())
