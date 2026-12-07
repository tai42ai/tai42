"""What makes two model calls the same call."""

import pytest

pytest.importorskip("langgraph")

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from tai42_kit.llm.replay._errors import ModelReplayKeyError
from tai42_kit.llm.replay._key import chat_projection, classifier_projection, embedding_projection, key_of

_TOOL = {"type": "function", "function": {"name": "echo", "parameters": {"type": "object"}}}


def _messages(system: str = "be brief", **answer):
    return [
        SystemMessage(system),
        HumanMessage("hello"),
        AIMessage("", tool_calls=[{"name": "echo", "args": {"a": 1, "b": 2}, "id": "call-1"}], **answer),
        ToolMessage("hello", tool_call_id="call-1"),
    ]


def _chat_key(model: str = "m", messages=None, stop=None, **params) -> str:
    return key_of(chat_projection(model, messages or _messages(), stop, params))


def test_the_same_call_has_the_same_key():
    assert _chat_key() == _chat_key()


def test_run_specific_message_fields_do_not_change_the_key():
    stamped = _messages(
        id="run-7",
        response_metadata={"request_id": "r"},
        usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    )
    assert _chat_key(messages=stamped) == _chat_key()


def test_keyword_order_does_not_change_the_key():
    assert _chat_key(tools=[_TOOL], tool_choice="auto") == _chat_key(tool_choice="auto", tools=[_TOOL])


@pytest.mark.parametrize(
    "changed",
    [
        {"model": "other"},
        {"messages": _messages(system="be long")},
        {"messages": _messages()[:-1]},
        {"messages": [*_messages()[:-1], ToolMessage("hello", tool_call_id="call-1", status="error")]},
        {"messages": [*_messages()[:-1], ToolMessage("hello", tool_call_id="call-2")]},
        {"messages": _messages(additional_kwargs={"reasoning": "r"})},
        {"stop": ["END"]},
        {"tools": [_TOOL]},
        {"tools": [{**_TOOL, "type": "other"}]},
        {"temperature": 0.5},
    ],
)
def test_a_change_the_model_sees_changes_the_key(changed):
    assert _chat_key(**changed) != _chat_key()


def test_the_two_embedding_operations_are_two_calls():
    documents = key_of(embedding_projection("m", "documents", ["a"], {}, {}))
    assert documents == key_of(embedding_projection("m", "documents", ["a"], {}, {}))
    assert documents != key_of(embedding_projection("m", "query", ["a"], {}, {}))
    assert documents != key_of(embedding_projection("m", "documents", ["a"], {"dimensions": 2}, {}))


def test_an_embedding_setting_json_cannot_render_is_refused_by_name():
    with pytest.raises(ModelReplayKeyError, match="setting 'frobnicate'"):
        key_of(embedding_projection("m", "query", ["a"], {}, {"frobnicate": object()}))


def test_the_kind_is_part_of_the_key():
    projection = classifier_projection("m", {"state": "s"})
    assert key_of(projection) != key_of({**projection, "kind": "chat"})


@pytest.mark.parametrize("value", [object(), float("nan"), {1, 2}])
def test_a_keyword_json_cannot_render_is_refused_by_name(value):
    with pytest.raises(ModelReplayKeyError, match="'frobnicate'"):
        _chat_key(tools=[_TOOL], frobnicate=value)


def test_message_content_json_cannot_render_is_refused():
    with pytest.raises(ModelReplayKeyError, match="input"):
        _chat_key(messages=[HumanMessage([{"type": "text", "text": object()}])])
