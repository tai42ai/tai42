"""The loop's own tools in a model call: the names no tool or preset may carry, and the form ``call_tool`` takes."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from tai42_kit.llm.tools_on_demand import CALL_TOOL_NAME, TOOL_SEARCH_NAME

from tai42_skeleton.operations.errors import BadRequestError

from ..._fakes.scripted_chat import answer
from ._rig import Rig, RigTool, rig_bound


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


@pytest.mark.parametrize("name", [TOOL_SEARCH_NAME, CALL_TOOL_NAME])
@pytest.mark.parametrize("given", ["tool", "preset"])
async def test_a_tool_or_preset_named_as_one_of_the_loops_own_is_refused_before_any_model_request(
    rig: Rig, given: str, name: str
) -> None:
    rig.tools.add(RigTool(name=name if given == "tool" else "clock", run=lambda: "noon"))
    model = rig.script(answer("never"))
    preset = {"name": name, "base_tool": "clock", "description": "again"}
    reach: dict[str, Any] = {"tools": [name]} if given == "tool" else {"presets": [preset]}

    with pytest.raises(BadRequestError, match=f"^duplicate tool name {name}$"):
        await rig.call(input={"text": "hi"}, **reach)

    assert model.sent == []


_PLACE = {
    "title": "Place",
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
    "additionalProperties": False,
}


@pytest.mark.parametrize(
    ("native", "last"),
    [
        (True, answer('{"city": "here"}')),
        (
            False,
            answer(tool_calls=[{"name": "Place", "args": {"city": "here"}, "id": "c2", "type": "tool_call"}]),
        ),
    ],
    ids=["native", "tool-tier"],
)
async def test_call_tool_takes_its_arguments_as_text_beside_every_form_of_a_structured_answer(
    rig: Rig, native: bool, last: Any
) -> None:
    clock = rig.tools.add(RigTool(name="clock", run=lambda zone: "noon"))
    args = {"name": "clock", "arguments": '{"zone": "north"}'}
    call = {"name": CALL_TOOL_NAME, "args": args, "id": "c1", "type": "tool_call"}
    model = rig.script(answer(tool_calls=[call]), last)
    model.profile = {"structured_output": native}

    result = await rig.call(input={"text": "hi"}, tools=["clock"], response_format=_PLACE)

    assert clock.calls == [{"zone": "north"}]
    assert result == {"city": "here"}
