"""The structured rail: the kit's plan bound to a loop, every answer that ends it judged and re-asked."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models.model_profile import ModelProfile
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatResult
from langchain_core.tools import tool
from langgraph.constants import TAG_NOSTREAM
from pydantic import BaseModel

from tai42_kit.llm.settings import llm_loop_settings
from tai42_kit.llm.structured import StructuredOutputPlan
from tai42_kit.llm.structured_rail import (
    NativeStructuredOutputStrategy,
    StructuredOutputRailMiddleware,
    StructuredOutputRetriesSpentError,
    structured_output_rail,
)

from ._scripted_chat import ScriptedChatModel, answer

_SCHEMA = {
    "title": "Answer",
    "type": "object",
    "properties": {"value": {"type": "integer"}},
    "required": ["value"],
    "additionalProperties": False,
}
_TOOL_TIER: ModelProfile = {}
_NATIVE_TIER: ModelProfile = {"structured_output": True}


class Reply(BaseModel):
    text: str


@tool
def lookup(q: str) -> str:
    """Look ``q`` up."""
    return f"found {q}"


def _call(name: str, args: dict[str, Any], call_id: str) -> dict[str, Any]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


def _model(profile: ModelProfile, *script: AIMessage) -> ScriptedChatModel:
    return ScriptedChatModel(script=list(script), profile=profile)


def _run(
    model: ScriptedChatModel, rail: StructuredOutputRailMiddleware, provider_tools: list[Any] | None = None
) -> dict[str, Any]:
    agent = create_agent(model, tools=provider_tools or [], middleware=[rail], response_format=rail.strategy)
    return asyncio.run(agent.ainvoke({"messages": [{"role": "user", "content": "q"}]}))


def _rail(
    model: ScriptedChatModel, response_format: Any, provider: str = "openai", *, retries: int = 3
) -> StructuredOutputRailMiddleware:
    return structured_output_rail(model, provider, response_format, binds_tools=False, retries=retries)


def _is_feedback(message: BaseMessage) -> bool:
    text = str(message.content)
    return text.startswith("Error: ") and text.endswith("Please fix your mistakes.")


# --- the tool tier -------------------------------------------------------------------------------


def test_a_conforming_tool_tier_answer_ends_the_run_validated() -> None:
    model = _model(_TOOL_TIER, answer(tool_calls=[_call("Answer", {"value": 7}, "c1")]))
    rail = _rail(model, _SCHEMA)

    state = _run(model, rail)

    assert state["structured_response"] == {"value": 7}
    assert rail.tool_names == ["Answer"]
    assert model.binds[0]["tools"] == ["Answer"]
    assert model.binds[0]["tool_choice"] == "any"


def test_a_non_conforming_answer_is_re_asked_in_place_and_left_out_of_the_messages() -> None:
    bad = answer(tool_calls=[_call("Answer", {"value": "seven"}, "c1")])
    good = answer(tool_calls=[_call("Answer", {"value": 7}, "c2")])
    model = _model(_TOOL_TIER, bad, good)

    state = _run(model, _rail(model, _SCHEMA))

    assert state["structured_response"] == {"value": 7}
    second = model.sent[1]
    assert second[-2] is bad
    assert isinstance(second[-1], ToolMessage)
    assert second[-1].tool_call_id == "c1"
    assert _is_feedback(second[-1])
    assert "'seven' is not of type 'integer'" in str(second[-1].content)
    assert bad not in state["messages"]
    assert [type(m) for m in state["messages"]] == [HumanMessage, AIMessage, ToolMessage]


class _ModelTagsSeen(AgentMiddleware):
    """Keeps the tags of the model each request it passes on carries."""

    def __init__(self) -> None:
        super().__init__()
        self.tags: list[list[str] | None] = []

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        self.tags.append(request.model.tags)
        return await handler(request)


def test_every_attempt_the_rail_judges_runs_on_a_model_that_streams_no_tokens() -> None:
    model = _model(
        _TOOL_TIER,
        answer(tool_calls=[_call("Answer", {"value": "seven"}, "c1")]),
        answer(tool_calls=[_call("Answer", {"value": 7}, "c2")]),
    )
    model.tags = ["caller"]
    rail = _rail(model, _SCHEMA)
    seen = _ModelTagsSeen()
    agent = create_agent(model, middleware=[rail, seen], response_format=rail.strategy)

    asyncio.run(agent.ainvoke({"messages": [{"role": "user", "content": "q"}]}))

    assert seen.tags == [["caller", TAG_NOSTREAM], ["caller", TAG_NOSTREAM]]
    assert model.tags == ["caller"]


class _ModelsSeen(AgentMiddleware):
    """Keeps the model object each request it passes on carries."""

    def __init__(self) -> None:
        super().__init__()
        self.models: list[Any] = []

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        self.models.append(request.model)
        return await handler(request)


class _SubstitutedFromStepTwo(AgentMiddleware):
    """Hands every model step after the first ``substitute`` in the request's model's place."""

    def __init__(self, substitute: ScriptedChatModel) -> None:
        super().__init__()
        self.substitute = substitute
        self.steps = 0

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        self.steps += 1
        return await handler(request if self.steps == 1 else request.override(model=self.substitute))


def test_every_step_on_one_model_runs_on_one_tagged_copy_of_it() -> None:
    model = _model(
        _TOOL_TIER,
        answer(tool_calls=[_call("lookup", {"q": "x"}, "c1")]),
        answer(tool_calls=[_call("lookup", {"q": "y"}, "c2")]),
        answer(tool_calls=[_call("Answer", {"value": 7}, "c3")]),
    )
    rail = _rail(model, _SCHEMA)
    seen = _ModelsSeen()
    agent = create_agent(model, tools=[lookup], middleware=[rail, seen], response_format=rail.strategy)

    asyncio.run(agent.ainvoke({"messages": [{"role": "user", "content": "q"}]}))

    assert len(seen.models) == 3
    assert seen.models[0] is seen.models[1] is seen.models[2]
    assert seen.models[0] is not model
    assert seen.models[0].tags == [TAG_NOSTREAM]


def test_a_substituted_model_runs_on_one_tagged_copy_of_its_own() -> None:
    model = _model(_TOOL_TIER, answer(tool_calls=[_call("lookup", {"q": "x"}, "c1")]))
    substitute = _model(
        _TOOL_TIER,
        answer(tool_calls=[_call("lookup", {"q": "y"}, "c2")]),
        answer(tool_calls=[_call("Answer", {"value": 7}, "c3")]),
    )
    substitute.tags = ["substitute"]
    rail = _rail(model, _SCHEMA)
    seen = _ModelsSeen()
    agent = create_agent(
        model,
        tools=[lookup],
        middleware=[_SubstitutedFromStepTwo(substitute), rail, seen],
        response_format=rail.strategy,
    )

    asyncio.run(agent.ainvoke({"messages": [{"role": "user", "content": "q"}]}))

    first, second, third = seen.models
    assert first.tags == [TAG_NOSTREAM]
    assert second is third
    assert second is not first
    assert second is not substitute
    assert second.tags == ["substitute", TAG_NOSTREAM]
    assert substitute.tags == ["substitute"]


def test_a_pydantic_answer_that_does_not_parse_is_re_asked_and_the_next_validated() -> None:
    model = _model(
        _TOOL_TIER,
        answer(tool_calls=[_call("Reply", {"text": 5}, "c1")]),
        answer(tool_calls=[_call("Reply", {"text": "hi"}, "c2")]),
    )

    state = _run(model, _rail(model, Reply))

    assert state["structured_response"] == Reply(text="hi")
    assert "Failed to parse structured output for tool 'Reply'" in str(model.sent[1][-1].content)


def test_a_final_text_answer_is_re_asked_through_the_tools() -> None:
    text = answer("the value is 7")
    model = _model(_TOOL_TIER, text, answer(tool_calls=[_call("Answer", {"value": 7}, "c1")]))

    state = _run(model, _rail(model, _SCHEMA))

    assert state["structured_response"] == {"value": 7}
    assert model.sent[1][-2] is text
    feedback = model.sent[1][-1]
    assert isinstance(feedback, HumanMessage)
    assert feedback.content == (
        "Error: no structured answer was returned: call one of the tools 'Answer' with arguments that match "
        "its schema\n Please fix your mistakes."
    )


def test_an_answer_whose_only_call_did_not_parse_has_that_call_answered() -> None:
    broken = answer(
        invalid_tool_calls=[
            {"name": "Answer", "args": "{bad", "id": "c9", "error": "bad json", "type": "invalid_tool_call"}
        ]
    )
    model = _model(_TOOL_TIER, broken, answer(tool_calls=[_call("Answer", {"value": 1}, "c1")]))

    state = _run(model, _rail(model, _SCHEMA))

    assert state["structured_response"] == {"value": 1}
    feedback = model.sent[1][-1]
    assert isinstance(feedback, ToolMessage)
    assert feedback.tool_call_id == "c9"
    assert _is_feedback(feedback)


def test_an_answer_calling_a_tool_continues_the_loop_unjudged() -> None:
    model = _model(
        _TOOL_TIER,
        answer(tool_calls=[_call("lookup", {"q": "x"}, "t1")]),
        answer(tool_calls=[_call("Answer", {"value": 2}, "c1")]),
    )

    state = _run(model, _rail(model, _SCHEMA), [lookup])

    assert state["structured_response"] == {"value": 2}
    assert not any(_is_feedback(m) for request in model.sent for m in request)
    assert any(isinstance(m, ToolMessage) and m.content == "found x" for m in state["messages"])


def test_each_one_of_variant_is_a_tool_of_the_rail() -> None:
    schema = {"title": "Pick", "oneOf": [{**_SCHEMA, "title": "A"}, {**_SCHEMA, "title": "B"}]}
    model = _model(_TOOL_TIER)
    assert _rail(model, schema).tool_names == ["A", "B"]


_UNTITLED_A = {"type": "object", "properties": {"a": {"type": "string"}}}
_UNTITLED_B = {"type": "object", "properties": {"b": {"type": "integer"}}}


@pytest.mark.parametrize(
    ("schema", "leaf_titles"),
    [
        (
            {"title": "Pick", "oneOf": [{**_SCHEMA, "title": "A"}, {"oneOf": [{**_SCHEMA, "title": "B"}]}]},
            ["A", "B"],
        ),
        (
            {"title": "Pick", "anyOf": [{"oneOf": [_UNTITLED_A, _UNTITLED_B]}, {**_SCHEMA, "title": "A"}]},
            ["Pick_any0", "Pick_any1", "A"],
        ),
    ],
    ids=["nested oneOf", "anyOf holding a oneOf"],
)
def test_the_rail_binds_one_tool_per_leaf_of_the_kits_walk(schema: dict[str, Any], leaf_titles: list[str]) -> None:
    assert _rail(_model(_TOOL_TIER), schema).tool_names == leaf_titles


# --- the native tier -----------------------------------------------------------------------------


def test_the_native_tier_binds_the_kits_kwargs_and_binds_no_tool() -> None:
    model = _model(_NATIVE_TIER, answer('{"value": 3}'))
    rail = _rail(model, _SCHEMA)

    state = _run(model, rail)

    assert isinstance(rail.strategy, NativeStructuredOutputStrategy)
    assert rail.tool_names == []
    assert state["structured_response"] == {"value": 3}
    assert model.binds[0]["tools"] == []
    assert model.binds[0]["response_format"]["type"] == "json_schema"
    assert model.binds[0]["response_format"]["json_schema"]["name"] == "Answer"


def test_a_native_answer_that_is_not_json_is_re_asked() -> None:
    model = _model(_NATIVE_TIER, answer("seven"), answer('{"value": 7}'))

    state = _run(model, _rail(model, _SCHEMA))

    assert state["structured_response"] == {"value": 7}
    feedback = model.sent[1][-1]
    assert isinstance(feedback, HumanMessage)
    assert _is_feedback(feedback)
    assert "Native structured output expected valid JSON" in str(feedback.content)


def test_a_native_null_the_schema_refuses_is_re_asked_with_its_failure() -> None:
    model = _model(_NATIVE_TIER, answer("null"), answer('{"value": 1}'))

    state = _run(model, _rail(model, _SCHEMA))

    assert state["structured_response"] == {"value": 1}
    feedback = model.sent[1][-1]
    assert _is_feedback(feedback)
    assert "None is not of type 'object'" in str(feedback.content)


@pytest.mark.parametrize("tools", [[], [lookup]], ids=["no tool", "a tool"])
def test_a_native_null_the_schema_allows_ends_the_run(tools: list[Any]) -> None:
    schema = {"title": "Maybe", "anyOf": [_SCHEMA, {"type": "null"}]}
    model = _model(_NATIVE_TIER, answer("null"))

    state = _run(model, _rail(model, schema, "anthropic"), tools)

    assert state["structured_response"] is None
    assert len(model.sent) == 1


def test_a_native_answer_calling_a_tool_is_no_null_answer() -> None:
    schema = {"title": "Maybe", "anyOf": [_SCHEMA, {"type": "null"}]}
    model = _model(_NATIVE_TIER, answer(tool_calls=[_call("lookup", {"q": "x"}, "t1")]), answer('{"value": 1}'))

    state = _run(model, _rail(model, schema, "anthropic"), [lookup])

    assert state["structured_response"] == {"value": 1}
    assert len(model.sent) == 2


# --- the bound -----------------------------------------------------------------------------------


def test_a_rail_that_spent_its_re_prompts_raises_from_the_last_failure() -> None:
    bad = [answer(tool_calls=[_call("Answer", {"value": "x"}, f"c{n}")]) for n in range(3)]
    model = _model(_TOOL_TIER, *bad)

    with pytest.raises(StructuredOutputRetriesSpentError) as raised:
        _run(model, _rail(model, _SCHEMA, retries=2))

    assert str(raised.value) == "the model produced no output matching response_format after 3 attempts"
    assert raised.value.attempts == 3
    assert "'x' is not of type 'integer'" in str(raised.value.__cause__)
    assert len(model.sent) == 3


def test_answers_that_say_nothing_spend_the_re_prompts_like_any_other() -> None:
    model = _model(_TOOL_TIER, answer(), answer(), answer())

    with pytest.raises(StructuredOutputRetriesSpentError) as raised:
        _run(model, _rail(model, _SCHEMA, retries=2))

    assert raised.value.attempts == 3
    assert len(model.sent) == 3


@pytest.mark.parametrize("retries", [0, 5])
def test_the_re_prompts_are_those_handed_in_whatever_the_installation_allows(retries: int) -> None:
    assert llm_loop_settings().structured_output_retries not in (0, 5)
    model = _model(_TOOL_TIER, *[answer("no") for _ in range(retries + 1)])

    with pytest.raises(StructuredOutputRetriesSpentError) as raised:
        _run(model, _rail(model, _SCHEMA, retries=retries))

    assert raised.value.attempts == retries + 1


def test_the_re_prompts_are_counted_over_the_whole_run() -> None:
    plan = StructuredOutputPlan(
        mode="tool", name="Answer", provider="openai", validation_schema=_SCHEMA, tool_schema=_SCHEMA
    )
    rail = StructuredOutputRailMiddleware(plan, retries=1)
    model = _model(
        _TOOL_TIER,
        answer("no"),
        answer(tool_calls=[_call("lookup", {"q": "x"}, "t1")]),
        answer("still no"),
    )

    with pytest.raises(StructuredOutputRetriesSpentError, match="after 2 attempts"):
        _run(model, rail, [lookup])


def test_a_model_failure_propagates_as_it_is() -> None:
    class _Down(ScriptedChatModel):
        def _generate(
            self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any
        ) -> ChatResult:
            raise RuntimeError("provider down")

    model = _Down(script=[], profile=_TOOL_TIER)

    with pytest.raises(RuntimeError) as raised:
        _run(model, _rail(model, _SCHEMA))

    assert type(raised.value) is RuntimeError
    assert str(raised.value) == "provider down"


# --- the strategy's own refusals -----------------------------------------------------------------


def test_a_native_strategy_refuses_a_tool_plan() -> None:
    plan = StructuredOutputPlan(
        mode="tool", name="Answer", provider="openai", validation_schema=_SCHEMA, tool_schema=_SCHEMA
    )
    with pytest.raises(ValueError, match=r"^a native structured-output strategy needs a native plan$"):
        NativeStructuredOutputStrategy(plan)


def test_a_rail_refuses_a_tool_plan_with_nothing_to_bind() -> None:
    plan = StructuredOutputPlan(mode="tool", name="Answer", provider="openai", validation_schema=_SCHEMA)
    with pytest.raises(ValueError, match=r"^a tool structured-output strategy needs the plan's tool schema$"):
        StructuredOutputRailMiddleware(plan, retries=1)
