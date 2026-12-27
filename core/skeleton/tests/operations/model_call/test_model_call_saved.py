"""A saved model call — a preset over ``model_call`` — run end to end on the platform's own app.

The preset bakes the call's instructions and its tools; a dispatch of it runs the operation with the baked fields and
the caller's input, the model calling the baked tool through its handle, and opens one row of kind ``model-call``
naming the preset.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from langchain_core.messages import SystemMessage, ToolMessage
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.secrets import SecretValue
from tai42_kit.llm import call_model, models
from tai42_kit.llm.settings import LLMSettings
from tai42_kit.net.testing import StubReply, routed_reply_server

from tai42_skeleton.operations.model_call.pause.index import pause_index

from ..._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from ..._fakes.scripted_chat import answer, call
from ._asking_platform import ask_call, asking_platform
from ._rig import DURABLE, RigStores, bind_rig_stores, on_the_platform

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


_KEY = "the-providers-key"
_REFERENCE = "!ENV ${SAVED_CALL_KEY}"


def _asks_then_answers(request: dict[str, Any]) -> StubReply:
    """A chat completion: a call of ``ask`` where the request binds it and holds no result of it, else ``hi``."""
    message: dict[str, Any] = {"role": "assistant", "content": "hi"}
    body = json.loads(request["body"])
    if body.get("tools") and not any(sent["role"] == "tool" for sent in body["messages"]):
        asked = ask_call()
        function = {"name": "ask", "arguments": json.dumps(asked["args"])}
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": asked["id"], "type": "function", "function": function}],
        }
    completion = {
        "id": "r1",
        "object": "chat.completion",
        "created": 1,
        "model": "m",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
    return 200, {"Content-Type": "application/json"}, json.dumps(completion)


@pytest.mark.usefixtures("access_control_off")
@pytest.mark.parametrize("saved", [True, False], ids=["a saved reference", "a callers text"])
async def test_a_saved_reference_reaches_the_provider_as_its_value_and_a_pause_as_the_reference(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any, saved: bool
) -> None:
    monkeypatch.setenv("SAVED_CALL_KEY", _KEY)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    models._cached_llm.cache_clear()
    async with asking_platform(monkeypatch, fake_redis) as platform:
        monkeypatch.setattr(call_model, "get_llm_async", models.get_llm_async)
        monkeypatch.setattr(call_model, "llm_settings", lambda: LLMSettings(model="m"))
        with routed_reply_server(_asks_then_answers) as server:
            fixed = {
                "llm_provider": "openai",
                "llm_kwargs": {"base_url": f"{server.base_url}/v1", "api_key": _REFERENCE},
                "checkpoint_provider": DURABLE,
            }
            on_thread: dict[str, Any] = {"input": {"text": "go"}, "thread": "t"}
            if saved:
                await platform.saved_call("alone", **{k: v for k, v in fixed.items() if k != "checkpoint_provider"})
                assert await platform.run("alone", input={"text": "go"}) == "hi"
                await platform.saved_call("keyed", **fixed)
                assert await platform.run("keyed", **on_thread) == "hi"
                await platform.saved_call("asking", tools=["ask"], **fixed)
                paused = await platform.run("asking", **{**on_thread, "thread": "u"})
            else:
                paused = await platform.run(**on_thread, tools=["ask"], **fixed)
            assert isinstance(paused, SuspendedInteraction)
            [question] = await platform.questions()
            stored = json.dumps(await pause_index().read_entry(question))
            await platform.answer(question, "blue")

            assert await platform.waiting_outcomes() == [("finished", "hi")]
            sent = {request["headers"]["authorization"] for request in server.requests}
    models._cached_llm.cache_clear()
    assert sent == {f"Bearer {_KEY if saved else _REFERENCE}"}
    assert _KEY not in stored
    assert _REFERENCE in stored


@pytest.mark.usefixtures("access_control_off")
@pytest.mark.parametrize("on_thread", [{}, {"thread": "t", "checkpoint_provider": DURABLE}], ids=["alone", "a thread"])
async def test_a_key_that_names_no_reference_reaches_the_provider_of_a_call_that_does_not_pause(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any, on_thread: dict[str, Any]
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    models._cached_llm.cache_clear()
    async with asking_platform(monkeypatch, fake_redis) as platform:
        monkeypatch.setattr(call_model, "get_llm_async", models.get_llm_async)
        monkeypatch.setattr(call_model, "llm_settings", lambda: LLMSettings(model="m"))
        with routed_reply_server(_asks_then_answers) as server:
            keyed = {"base_url": f"{server.base_url}/v1", "api_key": SecretValue(_KEY)}
            answered = await platform.run(input={"text": "go"}, llm_provider="openai", llm_kwargs=keyed, **on_thread)
            assert answered == "hi"
            assert [request["headers"]["authorization"] for request in server.requests] == [f"Bearer {_KEY}"]
    models._cached_llm.cache_clear()
