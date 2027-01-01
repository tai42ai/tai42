"""The tools a model call hands its model: every one the call names, with its definition, in one order."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel, PrivateAttr
from tai42_contract.interactions import SuspendedInteraction
from tai42_kit.llm.loop import LoopThread, build_model_loop
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call.names import stored_thread_name
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call

from ..._fakes.scripted_chat import ScriptedChatModel, answer, call
from ._asking_platform import asking_platform
from ._rig import DURABLE, Rig, RigStores, RigTool, asking_tool, rig_bound


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


class _KeepsBoundTools(ScriptedChatModel):
    """A scripted model that keeps the tools and the keywords of each request's bind."""

    _binds: list[tuple[list[Any], dict[str, Any]]] = PrivateAttr(default_factory=list)

    def __init__(self, script: list[Any]) -> None:
        super().__init__(script)

    def bind_tools(self, tools: Any, **kwargs: Any) -> _KeepsBoundTools:  # type: ignore[override]
        self._binds.append((list(tools), kwargs))
        return self


def _scripted(stores: RigStores, *steps: Any) -> _KeepsBoundTools:
    model = _KeepsBoundTools(list(steps))
    stores.models.append(model)
    return model


def _definitions(tools: list[Any]) -> list[tuple[str, str, Any]]:
    return [(tool.name, tool.description, tool.args_schema) for tool in tools if isinstance(tool, StructuredTool)]


def _schema(index: int) -> dict[str, Any]:
    return {"type": "object", "properties": {f"word_{index}": {"type": "string"}}, "required": [f"word_{index}"]}


@pytest.mark.parametrize("count", [5, 500])
async def test_every_tool_of_the_call_is_bound_with_its_definition_beside_the_instructions_alone(
    rig: Rig, count: int
) -> None:
    names = [f"tool_{index:03}" for index in range(count)]
    for index, name in enumerate(names):
        rig.tools.add(
            RigTool(
                name=name,
                run=lambda **given: "done",
                description=f"The {name} tool.\nIts second line.",
                input_schema=_schema(index),
            )
        )
    model = _scripted(rig, call("tool_003", word_3="x"), answer("all done"))
    instructions = "  Be brief.\n\n- Never guess: é."

    # The reach is sorted, whatever order the call names its tools in.
    ended = await rig.call(input={"text": "go"}, instructions={"content": instructions}, tools=names[::-1])

    assert ended == "all done"
    assert rig.tools.tools["tool_003"].calls == [{"word_3": "x"}]
    wanted = [(name, f"The {name} tool.\nIts second line.", _schema(index)) for index, name in enumerate(names)]
    assert [_definitions(tools) for tools, _ in model._binds] == [wanted, wanted]
    for request in model.sent:
        assert [message.text for message in request if isinstance(message, SystemMessage)] == [instructions]


async def test_a_preset_is_bound_with_its_own_name_words_and_open_arguments(rig: Rig) -> None:
    schema = {
        "$defs": {"Zone": {"enum": ["north", "south"]}},
        "type": "object",
        "properties": {"zone": {"$ref": "#/$defs/Zone"}, "day": {"type": "string"}},
        "required": ["zone", "day"],
    }
    clock = rig.tools.add(RigTool(name="clock", run=lambda zone, day: "noon", input_schema=schema))
    model = _scripted(rig, call("north_clock", day="monday", zone="south"), answer("noon it is"))
    preset = {"name": "north_clock", "base_tool": "clock", "description": "North.", "fixed_kwargs": {"zone": "north"}}

    assert await rig.call(input={"text": "when"}, presets=[preset]) == "noon it is"

    assert clock.calls == [{"zone": "north", "day": "monday"}]
    own = {"$defs": schema["$defs"], "type": "object", "properties": {"day": {"type": "string"}}, "required": ["day"]}
    assert _definitions(model._binds[0][0]) == [("north_clock", "North.", own)]


@pytest.mark.parametrize("given", ["tool", "preset"])
@pytest.mark.parametrize("name", ["tool_search", "call_tool"])
async def test_a_tool_or_preset_of_any_name_works_as_any_other(rig: Rig, given: str, name: str) -> None:
    base = rig.tools.add(RigTool(name=name if given == "tool" else "clock", run=lambda: "noon"))
    model = _scripted(rig, call(name), answer("noon it is"))
    preset = {"name": name, "base_tool": "clock", "description": "again"}
    reach: dict[str, Any] = {"tools": [name]} if given == "tool" else {"presets": [preset]}

    assert await rig.call(input={"text": "when"}, **reach) == "noon it is"

    assert base.calls == [{}]
    assert [name for name, _, _ in _definitions(model._binds[0][0])] == [name]


async def test_two_tools_of_one_name_are_refused_before_any_model_request(rig: Rig) -> None:
    rig.tools.add(RigTool(name="clock", run=lambda: "noon"))
    model = rig.script(answer("never"))
    preset = {"name": "clock", "base_tool": "clock", "description": "again"}

    with pytest.raises(BadRequestError, match=r"^duplicate tool name clock$"):
        await rig.call(input={"text": "hi"}, tools=["clock"], presets=[preset])

    assert model.sent == []


_PLACE = {
    "title": "Place",
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
    "additionalProperties": False,
}


@pytest.mark.parametrize("with_tools", [True, False])
async def test_a_structured_answer_is_the_providers_own_only_where_the_call_binds_no_tool(
    rig: Rig, with_tools: bool
) -> None:
    clock = rig.tools.add(RigTool(name="clock", run=lambda zone: "noon", input_schema=_schema(0)))
    structured = [call("clock", zone="north"), call("Place", "c2", city="here")] if with_tools else []
    model = _scripted(rig, *(structured or [answer('{"city": "here"}')]))
    model.profile = {"structured_output": True}

    ended = await rig.call(
        input={"text": "where"},
        llm_provider="openai",
        response_format=_PLACE,
        tools=["clock"] if with_tools else None,
    )

    assert ended == {"city": "here"}
    if with_tools:
        assert clock.calls == [{"zone": "north"}]
        assert [_definitions(tools)[0] for tools, _ in model._binds] == [("clock", clock.description, _schema(0))] * 2
        assert all("strict" not in kwargs and "response_format" not in kwargs for _, kwargs in model._binds)
    else:
        assert [(tools, "response_format" in kwargs) for tools, kwargs in model._binds] == [([], True)]


def _calls(name: str, arguments: dict[str, Any], call_id: str) -> AIMessage:
    return answer(tool_calls=[{"id": call_id, "name": name, "args": arguments}])


#: What a thread may hold of two tools no call binds: a search, and a call that was refused.
_UNBOUND_CALLS: list[BaseMessage] = [
    HumanMessage("find"),
    _calls("tool_search", {"query": "ask"}, "s1"),
    ToolMessage(content='[{"name": "ask"}]', tool_call_id="s1", name="tool_search"),
    _calls("call_tool", {"name": "gone", "arguments": "{}"}, "s2"),
    ToolMessage(content="gone is not there", tool_call_id="s2", name="call_tool", status="error"),
    answer("found"),
]


async def _hold(rig: Rig, messages: list[BaseMessage]) -> None:
    """Let ``alice``'s thread ``t`` hold ``messages``, as earlier calls left them."""
    thread = LoopThread(rig.savers.setdefault(DURABLE, InMemorySaver()), stored_thread_name("alice", "t"))
    loop = await build_model_loop(
        ScriptedChatModel([]), "openai", tools=[], instructions="", max_steps=1, thread=thread
    )
    await loop.write(messages)


async def test_a_stored_conversation_with_calls_of_tools_no_longer_bound_goes_on(rig: Rig) -> None:
    clock = rig.tools.add(RigTool(name="clock", run=lambda: "noon"))
    await _hold(rig, _UNBOUND_CALLS)
    copied = _calls("call_tool", {"name": "clock", "arguments": "{}"}, "c1")
    model = _scripted(rig, copied, call("clock", "c2"), answer("noon it is"))

    ended = await rig.call(input={"text": "when"}, thread="t", checkpoint_provider=DURABLE, tools=["clock"])

    assert ended == "noon it is"
    assert clock.calls == [{}]
    stored = [m for m in model.sent[0] if not isinstance(m, SystemMessage)][: len(_UNBOUND_CALLS)]
    assert [(m.type, m.text, getattr(m, "tool_calls", None)) for m in stored] == [
        (m.type, m.text, getattr(m, "tool_calls", None)) for m in _UNBOUND_CALLS
    ]
    assert model.sent[1][-1].text == "Error: call_tool is not a valid tool, try one of [clock]."


async def test_a_call_parked_over_such_a_conversation_is_taken_up(rig: Rig) -> None:
    rig.tools.add(asking_tool("q1"))
    await _hold(rig, _UNBOUND_CALLS)
    _scripted(rig, call("ask"))
    fields: dict[str, Any] = {"thread": "t", "checkpoint_provider": DURABLE, "tools": ["ask"]}
    assert isinstance(await rig.call(input={"text": "go"}, **fields), SuspendedInteraction)
    model = _scripted(rig, answer("blue it is"))

    assert await resume_model_call("q1", "blue") == "blue it is"

    assert model.sent[0][-1].text == "blue"
    assert [name for name, _, _ in _definitions(model._binds[0][0])] == ["ask"]


class _Window(BaseModel):
    """A stretch of days."""

    start: str
    days: int = 1


@pytest.mark.usefixtures("preset_use_admitted", "access_control_off")
async def test_a_missing_required_field_is_the_tools_own_refusal_naming_it(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any
) -> None:
    ran: list[Any] = []
    steps = [call("watch", window={"days": 2}), call("watch", "c2", level="low", window={"start": "monday"})]

    async with asking_platform(monkeypatch, fake_redis) as platform:
        model = _scripted(platform.stores, *steps, answer("watching"))

        @platform.app.tools.tool(force=True, name="watch")
        async def watch(window: _Window, level: Literal["low", "high"]) -> str:
            """Watch a window."""
            ran.append((window, level))
            return "done"

        assert await platform.run(input={"text": "watch it"}, tools=["watch"]) == "watching"

    refused, done = (request[-1] for request in model.sent[1:])
    assert isinstance(refused, ToolMessage)
    assert refused.status == "error"
    assert refused.text.startswith("Error calling tool 'watch': invalid arguments: ")
    assert "level: Missing required argument" in refused.text
    assert "window.start: " in refused.text
    assert (done.text, ran) == ("done", [(_Window(start="monday"), "low")])
    [(_, _, schema)] = _definitions(model._binds[0][0])
    assert sorted(schema["required"]) == ["level", "window"]


_PRINTS_TOOLS = """
import asyncio, json
from typing import Literal
from tai42_contract.presets import PresetSpec
from tai42_contract.tools import RetryLevel
from langchain_core.utils.function_calling import convert_to_openai_tool
from tests._boot_read_bus import bus_built_as_the_boot_read
from tai42_skeleton.app.build import build_app
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.model_call.tools import model_tools

app = build_app()

async def main():
    with bus_built_as_the_boot_read(app):
        async with app.app_context(Manifest.model_validate({})):
            for index in sorted(range(40), key=lambda number: hash(str(number))):
                async def body(word: str, level: Literal["low", "high"] = "low", note: str | None = None) -> str:
                    return word
                app.tools.tool(force=True, name=f"word_{index:03}", description=f"Word {index}.")(body)
            with execution_identity_scope(CallerIdentity(user_id="alice", principal="alice", key_fingerprint="")):
                preset = PresetSpec(name="low", description="Low.", base_tool="word_001", fixed_kwargs={"level": "low"})
                tools = await model_tools(["word_*"], [preset], RetryLevel.NEVER_REACHED)
    print("TOOLS " + json.dumps([convert_to_openai_tool(handle) for handle in tools.handles]))

asyncio.run(main())
"""


def _printed_tools(seed: str) -> str:
    env = {**os.environ, "PYTHONHASHSEED": seed, "ACCESS_CONTROL_ENABLE": "false"}
    ran = subprocess.run(
        [sys.executable, "-c", _PRINTS_TOOLS],
        capture_output=True,
        text=True,
        env=env,
        cwd=Path(__file__).parents[3],
        timeout=WAIT_TIMEOUT_S,
        check=False,
    )
    lines = [line for line in ran.stdout.splitlines() if line.startswith("TOOLS ")]
    assert len(lines) == 1, ran.stderr
    return lines[0].removeprefix("TOOLS ")


def test_two_processes_bind_the_same_bytes_of_tools() -> None:
    first, second = _printed_tools("1"), _printed_tools("2")

    assert first == second
    names = [tool["function"]["name"] for tool in json.loads(first)]
    assert names == [*(f"word_{index:03}" for index in range(40)), "low"]
