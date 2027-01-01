"""The model call's refusals of its input, each before anything is written or run, and its attachment forms."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.messages.content import create_image_block
from pydantic import SecretStr, ValidationError
from tai42_contract.interactions import CallerAskLanding, declare_caller_ask_landing
from tai42_contract.template import TemplatedText
from tai42_kit.llm import call_model, models
from tai42_kit.llm.checkpoint.redis_thread_name import MAX_STORED_NAME_BYTES, CheckpointThreadNameError
from tai42_kit.llm.settings import LLMSettings

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call.errors import (
    CallerAskRefusedError,
    ProviderRefusalError,
    StructuredOutputCutOffError,
    ToolCallCutOffError,
)
from tai42_skeleton.operations.model_call.input import Attachment, ModelCallArguments
from tai42_skeleton.operations.model_call.names import minted_thread_name, stored_thread_name
from tai42_skeleton.tools.binding.errors import UnknownToolError, UnreachedToolError

from ..._fakes.scripted_chat import answer, call
from ._rig import DURABLE, Rig, RigTool, asking_tool, rig_bound


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


def test_a_principal_and_a_thread_make_one_stored_name_each() -> None:
    assert stored_thread_name("a", "b:c") == "model-call:a:b:c"
    assert stored_thread_name("a:b", "c") == "model-call:a%3Ab:c"
    assert stored_thread_name("a", "b:c") != stored_thread_name("a:b", "c")


def test_a_minted_name_is_the_principals_and_named_to_no_caller() -> None:
    first, second = minted_thread_name("a"), minted_thread_name("a")
    assert first.startswith("model-call:a:run-")
    assert first != second


@pytest.mark.parametrize(
    ("arguments", "refusal"),
    [
        ({"input": {}}, "empty input"),
        ({"input": {"unseen": [{"role": "user", "content": "x"}]}, "thread": "t"}, "empty input"),
        ({"input": {"text": ""}, "thread": "t"}, "empty input"),
        ({"input": {"text": {"content": "{% if false %}hi{% endif %}"}}, "thread": "t"}, "empty input"),
        ({"input": {"text": "hi", "unseen": [{"role": "user", "content": "x"}]}}, "unseen needs a thread"),
        ({"input": {"text": "hi"}, "checkpoint": "c1"}, "checkpoint needs a thread"),
        ({"input": {"text": "hi"}, "checkpoint_provider": "memory"}, "checkpoint_provider needs a thread"),
        (
            {"input": {"text": "hi", "unseen": [{"role": "system", "content": "x"}]}, "thread": "t"},
            "unseen line 0 needs role user or assistant and a content or an attachment",
        ),
        (
            {"input": {"text": "hi", "unseen": [{"role": "user", "content": " "}]}, "thread": "t"},
            "unseen line 0 needs role user or assistant and a content or an attachment",
        ),
        ({"input": {"text": "hi"}, "response_format": {"type": "object"}}, "response_format needs a top-level title"),
        (
            {"input": {"text": "hi"}, "thread": "t", "checkpoint_provider": "nowhere"},
            "Unsupported checkpoint provider: 'nowhere'; known: memory, postgres, redis, sqlite",
        ),
        (
            {"input": {"text": "hi"}, "instructions": {"id": "missing"}, "thread": "t"},
            "instructions references stored id 'missing', which could not be fetched: Template 'missing' not found.",
        ),
        (
            {"input": {"text": {"id": "missing"}}, "thread": "t"},
            "input.text references stored id 'missing', which could not be fetched: Template 'missing' not found.",
        ),
        (
            {"input": {"text": "hi"}, "instructions": {"content": "{{ nope.x }}"}, "thread": "t"},
            "instructions is not a renderable template: 'nope' is undefined",
        ),
        (
            {"input": {"text": {"content": "{{ nope.x }}"}}, "thread": "t"},
            "input.text is not a renderable template: 'nope' is undefined",
        ),
        (
            {"input": {"text": "hi"}, "response_format": {"content": "{{ nope.x }}"}, "thread": "t"},
            "response_format is not a renderable template: 'nope' is undefined",
        ),
    ],
)
async def test_a_refused_input_answers_its_text_before_any_model_request(
    rig: Rig, arguments: dict[str, Any], refusal: str
) -> None:
    model = rig.script()
    with pytest.raises(BadRequestError) as raised:
        await rig.call(**arguments)
    assert (raised.value.status, raised.value.message) == (400, refusal)
    assert model.sent == []
    assert all(not list(saver.list(None)) for saver in rig.savers.values())


@pytest.mark.parametrize(
    "named",
    [
        {"tools": ["nowhere"]},
        {"presets": [{"name": "p1", "base_tool": "nowhere", "description": "d"}]},
        {"tools": ["left"]},
    ],
    ids=["a tool", "a preset's base", "a tool gone since it was found"],
)
async def test_a_tool_the_call_may_not_name_is_refused_as_a_dispatch_of_it_is(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, named: dict[str, Any]
) -> None:
    async def gone(names: list[str], **_at: Any) -> list[Any]:
        raise UnknownToolError(names[0])

    model = rig.script()
    rig.tools.add(RigTool(name="left", run=lambda: "never"))
    monkeypatch.setattr(rig.tools, "get_client_tools", gone)
    with pytest.raises(UnreachedToolError) as raised:
        await rig.call(input={"text": "hi"}, thread="t", **named)
    assert (raised.value.status, raised.value.message) == (404, f"unknown tool: {raised.value.tool_name}")
    assert model.sent == []
    assert all(not list(saver.list(None)) for saver in rig.savers.values())


@pytest.mark.parametrize(
    ("llm_kwargs", "refusal"),
    [
        (
            {"temperature": "given-value"},
            "openai: temperature: Input should be a valid number, unable to parse string as a number",
        ),
        ({"model_kwargs": ["given-value"]}, "openai: model_kwargs: must be an object of settings by their names"),
        ({"model": ["given-value"]}, "openai: model: its value is refused"),
        (
            {"openai_proxy": "given-value"},
            "openai: the value of one of these settings is refused: api_key, model, openai_proxy",
        ),
        (
            {"provider": "google"},
            "openai: provider: is not a setting of the model; it is named beside the settings",
        ),
    ],
)
async def test_a_wrong_model_setting_is_refused_by_name_with_no_value_given_or_held(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, llm_kwargs: dict[str, Any], refusal: str
) -> None:
    monkeypatch.setattr(call_model, "get_llm_async", models.get_llm_async)
    monkeypatch.setattr(call_model, "llm_settings", lambda: LLMSettings(model="m", api_key=SecretStr("held-key")))
    with pytest.raises(BadRequestError) as raised:
        await rig.call(input={"text": "hi"}, thread="t", llm_provider="openai", llm_kwargs=llm_kwargs)
    assert (raised.value.status, raised.value.message) == (400, refusal)
    assert all(not list(saver.list(None)) for saver in rig.savers.values())


async def test_a_checkpoint_of_another_thread_is_refused_and_the_thread_stands_as_it_was(rig: Rig) -> None:
    for thread in ("t", "other"):
        rig.script(answer("kept"))
        await rig.call(input={"text": thread}, thread=thread, checkpoint_provider=DURABLE)
    saver = rig.savers[DURABLE]
    foreign = saver.get_tuple({"configurable": {"thread_id": stored_thread_name("alice", "other")}})
    assert foreign is not None
    checkpoint = foreign.config["configurable"]["checkpoint_id"]  # type: ignore[typeddict-item]
    stood = list(saver.list(None))
    model = rig.script()

    with pytest.raises(BadRequestError) as raised:
        await rig.call(input={"text": "hi"}, thread="t", checkpoint_provider=DURABLE, checkpoint=checkpoint)

    refusal = f"checkpoint {checkpoint} is not a checkpoint of thread t"
    assert (raised.value.status, raised.value.message) == (400, refusal)
    assert model.sent == []
    assert list(saver.list(None)) == stood


async def test_a_thread_name_its_store_cannot_find_again_is_refused_before_any_model_request_or_save(rig: Rig) -> None:
    model = rig.script(answer("never"))

    with pytest.raises(CheckpointThreadNameError):
        await rig.call(input={"text": "hi"}, thread="x" * MAX_STORED_NAME_BYTES, checkpoint_provider=DURABLE)

    assert model.sent == []
    assert all(not list(saver.list(None)) for saver in rig.savers.values())


async def test_a_name_two_tools_would_bind_is_refused(rig: Rig) -> None:
    rig.tools.add(RigTool(name="clock", run=lambda: "noon"))
    rig.script()
    with pytest.raises(BadRequestError, match="duplicate tool name clock"):
        await rig.call(
            input={"text": "hi"},
            tools=["clock"],
            presets=[{"name": "clock", "base_tool": "clock", "description": "again"}],
        )


@pytest.mark.parametrize(
    "value",
    [
        "media-1",
        {"file": "resource-1"},
        {"url": "https://example.com/a.png"},
        {"url": "http://example.com/a.png"},
        {"url": "data:image/png;base64,AAAA"},
    ],
)
def test_each_attachment_form_is_read(value: Any) -> None:
    assert Attachment.model_validate(value).root


@pytest.mark.parametrize(
    "value",
    [
        {"url": "ftp://example.com/a.png"},
        {"url": "data:text/plain;base64,AAAA"},
        {"url": "https:///a.png"},
        {"url": "data:image/png;base64,"},
        {"url": "data:image/png;base64,A"},
        {"url": "data:image/png,"},
        {"url": "data:image/png"},
    ],
)
def test_an_attachment_url_of_another_scheme_or_type_is_refused(value: Any) -> None:
    with pytest.raises(ValidationError):
        Attachment.model_validate(value)


def test_an_unknown_field_and_a_step_bound_below_one_are_refused_by_their_type() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ModelCallArguments.model_validate({"input": {"text": "hi"}, "colour": "blue"})
    with pytest.raises(ValidationError):
        ModelCallArguments.model_validate({"input": {"text": "hi"}, "max_steps": 0})


def test_a_response_format_naming_a_stored_schema_is_read_as_one_and_any_other_dict_as_the_schema() -> None:
    stored = ModelCallArguments.model_validate({"response_format": {"id": "colour"}}).response_format
    assert stored == TemplatedText(id="colour")
    schema = {"title": "Colour", "type": "object"}
    assert ModelCallArguments.model_validate({"response_format": schema}).response_format == schema


@pytest.mark.parametrize(
    ("given", "content"),
    [
        ({"text": "  "}, [{"type": "text", "text": "  "}]),
        (
            {"text": "", "attachments": [{"url": "https://example.com/cat.png"}]},
            [create_image_block(url="https://example.com/cat.png")],
        ),
    ],
    ids=["a text of spaces", "an empty text beside an attachment"],
)
async def test_an_input_that_is_not_empty_is_sent_as_given(rig: Rig, given: Any, content: list[Any]) -> None:
    model = rig.script(answer("ok"))
    await rig.call(input=given)
    [sent] = [m for m in model.sent[0] if isinstance(m, HumanMessage)]
    assert [{k: v for k, v in block.items() if k != "id"} for block in sent.content if isinstance(block, dict)] == [
        {k: v for k, v in block.items() if k != "id"} for block in content
    ]


async def test_an_image_url_is_handed_to_the_model_as_given(rig: Rig) -> None:
    model = rig.script(answer("a cat"))
    await rig.call(input={"text": "what is it?", "attachments": [{"url": "https://example.com/cat.png"}]})
    content = next(m for m in model.sent[0] if isinstance(m, HumanMessage)).content
    assert isinstance(content, list)
    assert any(isinstance(block, dict) and block.get("url") == "https://example.com/cat.png" for block in content)


_LINK = {"url": "https://example.com/cat.png"}
_LINK_REFUSAL = (
    "the model provider ollama takes an image as its bytes, never by its link: "
    "give the image as an upload, a stored file or a data: URI"
)


@pytest.mark.parametrize(
    "given",
    [
        {"text": "what is it?", "attachments": [_LINK]},
        {"text": "and?", "unseen": [{"role": "user", "content": "see", "attachments": [_LINK]}]},
    ],
)
async def test_an_image_link_for_a_provider_that_takes_none_is_refused_and_the_thread_stands_as_it_was(
    rig: Rig, given: dict[str, Any]
) -> None:
    rig.script(answer("kept"))
    await rig.call(input={"text": "hi"}, thread="t", checkpoint_provider=DURABLE, llm_provider="ollama")
    stood = list(rig.savers[DURABLE].list(None))
    model = rig.script()

    with pytest.raises(BadRequestError) as raised:
        await rig.call(input=given, thread="t", checkpoint_provider=DURABLE, llm_provider="ollama")

    assert (raised.value.status, raised.value.message) == (400, _LINK_REFUSAL)
    assert model.sent == []
    assert list(rig.savers[DURABLE].list(None)) == stood


async def test_a_provider_that_takes_no_link_is_handed_a_data_image_and_a_link_an_assistant_line_names(
    rig: Rig,
) -> None:
    model = rig.script(answer("a cat"))
    line = {"role": "assistant", "content": "here", "attachments": [_LINK]}
    given = {"text": "see", "attachments": [{"url": "data:image/png;base64,AAAA"}], "unseen": [line]}
    await rig.call(input=given, thread="t", checkpoint_provider=DURABLE, llm_provider="ollama")
    assert len(model.sent) == 1


async def test_a_call_that_can_ask_its_caller_where_no_question_lands_ends_at_its_start(rig: Rig) -> None:
    rig.tools.add(asking_tool("q1", caller=True))
    model = rig.script()
    with (
        declare_caller_ask_landing(CallerAskLanding(can_land=False, label="route-a")),
        pytest.raises(CallerAskRefusedError),
    ):
        await rig.call(input={"text": "hi"}, thread="t", tools=["ask"])
    assert model.sent == []
    assert all(not list(saver.list(None)) for saver in rig.savers.values())


async def test_an_answer_its_length_cut_inside_a_tool_call_ends_the_call_with_a_refusal_that_says_so(
    rig: Rig,
) -> None:
    cut_off = answer()
    cut_off.invalid_tool_calls = [
        {"name": "clock", "args": '{"at": "no', "id": "c1", "error": None, "type": "invalid_tool_call"}
    ]
    cut_off.response_metadata["finish_reason"] = "length"
    rig.script(cut_off)

    with pytest.raises(ToolCallCutOffError) as raised:
        await rig.call(input={"text": "hi"}, thread="t", checkpoint_provider=DURABLE)

    assert (raised.value.status, raised.value.code) == (422, "tool_call_cut_off")
    assert "'clock'" in raised.value.message
    assert rig.lines() == [("human", "hi")]


async def test_a_structured_answer_its_length_cut_ends_the_call_with_a_refusal_that_says_so(rig: Rig) -> None:
    cut_off = call("Place", city="Ro")
    cut_off.response_metadata["finish_reason"] = "length"
    model = rig.script(cut_off)
    place = {"title": "Place", "type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}

    with pytest.raises(StructuredOutputCutOffError) as raised:
        await rig.call(input={"text": "hi"}, response_format=place)

    assert (raised.value.status, raised.value.code) == (422, "structured_output_cut_off")
    assert "cut off by its length" in raised.value.message
    assert len(model.sent) == 1


class _ProviderAnswerError(Exception):
    """A provider's error answer carrying its HTTP status."""

    def __init__(self, status: int) -> None:
        self.status_code = status
        super().__init__(f"the provider answered {status}")


_PICTURE = {"url": "data:image/png;base64,AAAA"}
_LINES = [
    {"role": "user", "content": "look", "attachments": [_PICTURE]},
    {"role": "assistant", "content": "seen", "attachments": [_PICTURE]},
    {"role": "user", "attachments": [_PICTURE]},
]
_NAMED = "Attached file: inline image (image/png)"


async def _refused_with_lines(rig: Rig, status: int, *before: AIMessage) -> None:
    """A call on thread ``t`` that hands lines and an input, its provider answering ``status`` after ``before``."""
    rig.script(*before, _ProviderAnswerError(status))
    given = {"text": "read this", "attachments": [_PICTURE], "unseen": _LINES}
    with pytest.raises(ProviderRefusalError):
        await rig.call(input=given, thread="t", checkpoint_provider=DURABLE, tools=["clock"])


@pytest.mark.parametrize("status", [400, 413, 422])
async def test_an_input_the_provider_refuses_leaves_the_thread_and_its_lines_stay_in_words(
    rig: Rig, status: int
) -> None:
    rig.tools.add(RigTool(name="clock", run=lambda: "noon"))
    rig.script(answer("hello"))
    await rig.call(input={"text": "hi"}, thread="t", checkpoint_provider=DURABLE)

    await _refused_with_lines(rig, status)

    kept = [
        ("human", "hi"),
        ("ai", "hello"),
        ("human", f"look\n{_NAMED}"),
        ("ai", f"seen\n{_NAMED}"),
        ("human", _NAMED),
    ]
    assert rig.lines() == kept
    model = rig.script(answer("went on"))
    assert await rig.call(input={"text": "next"}, thread="t", checkpoint_provider=DURABLE) == "went on"
    sent = [message for message in model.sent[0] if isinstance(message, AIMessage | HumanMessage)]
    assert [(message.type, message.text) for message in sent] == [*kept, ("human", "next")]
    assert not any("base64" in str(message.content) for message in sent)


@pytest.mark.parametrize("status", [401, 429, 503])
async def test_an_input_stays_in_the_thread_after_any_other_failure_of_the_provider(rig: Rig, status: int) -> None:
    rig.tools.add(RigTool(name="clock", run=lambda: "noon"))

    await _refused_with_lines(rig, status)

    assert rig.lines() == [("human", "look"), ("ai", f"seen\n{_NAMED}"), ("human", ""), ("human", "read this")]


async def test_an_input_stays_in_the_thread_where_a_later_request_is_refused(rig: Rig) -> None:
    rig.tools.add(RigTool(name="clock", run=lambda: "noon"))

    await _refused_with_lines(rig, 400, call("clock"))

    assert rig.lines()[-3:] == [("human", "read this"), ("ai", ""), ("tool", "noon")]
