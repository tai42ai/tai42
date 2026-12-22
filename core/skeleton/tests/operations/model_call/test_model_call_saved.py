"""A saved model call — a preset over ``model_call`` — run end to end on the platform's own app.

The preset bakes the call's instructions and its tools; a dispatch of it runs the operation with the baked fields and
the caller's input, the model calling the baked tool through its handle, and opens one row of kind ``model-call``
naming the preset.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from langchain_core.messages import SystemMessage, ToolMessage

from ..._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from ..._fakes.scripted_chat import answer, call
from ._rig import RigStores, bind_rig_stores, on_the_platform

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "door_context")


def test_a_saved_model_call_runs_with_its_baked_fields_and_the_callers_input(
    preset_manager_restored: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = install_run_index_store(monkeypatch, RecordingRunIndexStore())
    stores = RigStores()
    bind_rig_stores(monkeypatch, stores)
    model = stores.script(call("clock"), answer("it is noon"))

    async def run() -> Any:
        async with on_the_platform(monkeypatch) as app:

            @app.tools.tool(force=True, name="clock")
            async def clock() -> str:
                """The time."""
                return "noon"

            await app.preset_manager.register(
                "timekeeper",
                "model_call",
                {"instructions": {"content": "Answer with the time."}, "tools": ["clock"]},
                [],
                "A saved model call that tells the time.",
            )
            return await app.tools.run_tool("timekeeper", {"input": {"text": "what time is it?"}})

    assert asyncio.run(run()) == "it is noon"
    first, second = model.sent
    assert isinstance(first[0], SystemMessage)
    assert str(first[0].content).startswith("Answer with the time.")
    assert [m.content for m in second if isinstance(m, ToolMessage)] == ["noon"]
    assert [(s["kind"], s["tool_name"], s["preset_name"]) for s in runs.starts] == [
        ("model-call", "timekeeper", "timekeeper")
    ]
    assert runs.outcomes == ["success"]
