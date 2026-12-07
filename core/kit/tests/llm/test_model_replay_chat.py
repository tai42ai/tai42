"""A chat model built in a replay mode answers from its recordings on every call path."""

import asyncio
import logging
from typing import Any

import pytest

pytest.importorskip("langgraph")

from langchain.agents.middleware import SummarizationMiddleware
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, message_chunk_to_message
from langchain_core.outputs import ChatGenerationChunk
from langgraph.runtime import Runtime
from pydantic import Field
from tai42_contract.errors import ErrorKind, error_kind

from tai42_kit.llm.replay import ModelCallNotRecordedError, ModelReplayUnsupportedError, replay_chat_model_class

from ._model_replay import CountingChatModel, files, read_json, set_replay


def _invoke(model, text="hi"):
    return model.invoke(text)


def _ainvoke(model, text="hi"):
    return asyncio.run(model.ainvoke(text))


def _merged(chunks):
    total = chunks[0]
    for chunk in chunks[1:]:
        total += chunk
    return message_chunk_to_message(total)


def _stream(model, text="hi"):
    return _merged(list(model.stream(text)))


def _astream(model, text="hi"):
    async def drain():
        return [chunk async for chunk in model.astream(text)]

    return _merged(asyncio.run(drain()))


_PATHS = [_invoke, _ainvoke, _stream, _astream]


def _replaying(monkeypatch, tmp_path, mode="record", **fields):
    set_replay(monkeypatch, mode, tmp_path)
    return replay_chat_model_class(CountingChatModel)(calls=[], **fields)


def test_off_returns_the_vendor_class_itself():
    assert replay_chat_model_class(CountingChatModel) is CountingChatModel


def test_the_class_is_the_vendors_to_every_reader(monkeypatch, tmp_path):
    set_replay(monkeypatch, "record", tmp_path)
    built = replay_chat_model_class(CountingChatModel)
    assert issubclass(built, CountingChatModel)
    assert built is replay_chat_model_class(CountingChatModel)
    assert built is not CountingChatModel
    assert built.lc_id() == CountingChatModel.lc_id()


@pytest.mark.parametrize("call", _PATHS)
def test_record_calls_live_once_and_then_answers_from_the_file(monkeypatch, tmp_path, call):
    model = _replaying(monkeypatch, tmp_path)
    first = call(model)
    second = call(model)
    assert first.content == second.content == "answer 1"
    assert len(model.calls) == 1
    (path,) = files(tmp_path)
    stored = read_json(path)
    assert path.parent == tmp_path / "chat"
    assert stored["model"] == "fake-chat"
    assert stored["response"]["message"]["id"] is None


@pytest.mark.parametrize("replayed_by", _PATHS)
@pytest.mark.parametrize("recorded_by", _PATHS)
def test_a_recording_is_replayed_on_every_path(monkeypatch, tmp_path, recorded_by, replayed_by):
    recorded = recorded_by(_replaying(monkeypatch, tmp_path))
    replaying = _replaying(monkeypatch, tmp_path, mode="replay")
    replayed = replayed_by(replaying)
    (path,) = files(tmp_path)
    assert replaying.calls == []
    assert replayed.content == recorded.content
    assert replayed.usage_metadata == recorded.usage_metadata
    assert replayed.id != "vendor-id"
    assert replayed.response_metadata.pop("model_replay") == {"mode": "replay", "key": path.stem}
    assert "model_replay" not in recorded.response_metadata
    assert replayed.response_metadata["finish"] == "stop"
    assert replayed.response_metadata["model_name"] == "fake-chat-dated"
    assert recorded.response_metadata["model_name"] == "fake-chat-dated"


def test_a_replayed_stream_is_one_whole_chunk(monkeypatch, tmp_path):
    tool_calls = [{"name": "echo", "args": {"a": 1}, "id": "c1", "type": "tool_call"}]
    _replaying(monkeypatch, tmp_path, tool_calls=tool_calls).invoke("hi")
    chunks = list(_replaying(monkeypatch, tmp_path, mode="replay")._stream([HumanMessage("hi")]))
    (chunk,) = chunks
    assert isinstance(chunk, ChatGenerationChunk)
    assert isinstance(chunk.message, AIMessageChunk)
    assert chunk.message.id is None
    assert chunk.message.chunk_position == "last"
    assert chunk.message.tool_calls == tool_calls
    merged = message_chunk_to_message(chunk.message)
    replayed = _replaying(monkeypatch, tmp_path, mode="replay")._generate([HumanMessage("hi")])
    assert merged == replayed.generations[0].message


def test_an_attached_handler_receives_the_streamed_token(monkeypatch, tmp_path):
    class Tokens(BaseCallbackHandler):
        def __init__(self):
            self.seen = []

        def on_llm_new_token(self, token, **kwargs):
            self.seen.append(token)

    model = _replaying(monkeypatch, tmp_path)
    for _ in range(2):
        tokens = Tokens()
        list(model.stream("hi", config={"callbacks": [tokens]}))
        assert "".join(tokens.seen) == "answer 1"


@pytest.mark.filterwarnings("ignore::langchain_core._api.beta_decorator.LangChainBetaWarning")
def test_the_event_protocol_answers_from_the_recording(monkeypatch, tmp_path):
    model = _replaying(monkeypatch, tmp_path)
    for _ in range(2):
        assert model.stream_events("hi", version="v3").output.text == "answer 1"
    assert len(model.calls) == 1


@pytest.mark.filterwarnings("ignore::langchain_core._api.beta_decorator.LangChainBetaWarning")
def test_a_vendors_native_event_hook_cannot_bypass_the_recording(monkeypatch, tmp_path):
    class NativeEvents(CountingChatModel):
        def _stream_chat_model_events(self, *args, **kwargs):
            raise AssertionError("a live call outside the recording")

        async def _astream_chat_model_events(self, *args, **kwargs):
            raise AssertionError("a live call outside the recording")
            yield

    async def drain(model):
        stream = await model.astream_events("hi", version="v3")
        return await stream.output

    set_replay(monkeypatch, "record", tmp_path)
    model = replay_chat_model_class(NativeEvents)(calls=[])
    assert model.stream_events("hi", version="v3").output.text == "answer 1"
    assert asyncio.run(drain(model)).text == "answer 1"
    assert [call["hook"] for call in model.calls] == ["_stream"]


def test_bindings_dispatch_into_the_recording(monkeypatch, tmp_path):
    model = _replaying(monkeypatch, tmp_path)
    tool = {"type": "function", "function": {"name": "echo"}}
    assert model.bind(temperature=0.5).invoke("hi").content == "answer 1"
    assert model.bind(temperature=0.5).invoke("hi").content == "answer 1"
    assert model.bind_tools([tool]).invoke("hi").content == "answer 2"
    assert model.bind_tools([tool]).invoke("hi").content == "answer 2"
    assert model.invoke("hi", stop=["END"]).content == "answer 3"
    assert [call.get("tools") for call in model.calls] == [None, [tool], None]
    assert model.calls[-1]["stop"] == ["END"]


def test_a_replayed_turn_leads_to_the_recorded_next_turn(monkeypatch, tmp_path):
    def converse(model):
        history = [HumanMessage("hi")]
        history.append(model.invoke(history))
        history.append(HumanMessage("more"))
        return model.invoke(history).content

    assert converse(_replaying(monkeypatch, tmp_path)) == "answer 2"
    assert converse(_replaying(monkeypatch, tmp_path, mode="replay")) == "answer 2"


@pytest.mark.parametrize("call", _PATHS)
def test_losing_the_race_to_record_returns_the_published_answer(monkeypatch, tmp_path, call):
    winner = _replaying(monkeypatch, tmp_path)

    class Raced(CountingChatModel):
        def _answer(self, *args, **kwargs):
            winner.invoke("hi")
            super()._answer(*args, **kwargs)
            return "late answer"

    assert call(replay_chat_model_class(Raced)(calls=[])).content == "answer 1"


@pytest.mark.parametrize("call", _PATHS)
def test_a_call_with_no_recording_fails_loudly(monkeypatch, tmp_path, caplog, call):
    model = _replaying(monkeypatch, tmp_path, mode="replay")
    with caplog.at_level(logging.ERROR), pytest.raises(ModelCallNotRecordedError) as caught:
        call(model)
    (path,) = files(tmp_path)
    assert model.calls == []
    assert path.parent == tmp_path / "misses" / "chat"
    assert str(caught.value) == (
        f"no recording for this call: kind chat, model 'fake-chat', key {path.stem}; the request is written to "
        f"{path}; MODEL_REPLAY_MODE=replay makes no live call (use record to collect it)"
    )
    assert error_kind(caught.value) is ErrorKind.NOT_FOUND
    assert read_json(path)["input"] == [{"type": "human", "content": "hi"}]
    assert [record.getMessage() for record in caplog.records] == [str(caught.value)]


def test_a_failed_live_call_records_nothing(monkeypatch, tmp_path):
    class Failing(CountingChatModel):
        def _answer(self, *args, **kwargs):
            raise ConnectionError("down")

    set_replay(monkeypatch, "record", tmp_path)
    with pytest.raises(ConnectionError, match="down"):
        replay_chat_model_class(Failing)(calls=[]).invoke("hi")
    assert files(tmp_path) == []


class _Overflowing(CountingChatModel):
    """Refuses its first live call as too long for its context."""

    def _answer(self, *args, **kwargs):
        answer = super()._answer(*args, **kwargs)
        if len(self.calls) == 1:
            raise ContextOverflowError("too long")
        return answer


@pytest.mark.parametrize("call", _PATHS)
@pytest.mark.parametrize("again", _PATHS)
def test_a_context_overflow_is_recorded_and_raised_again(monkeypatch, tmp_path, call, again):
    set_replay(monkeypatch, "record", tmp_path)
    with pytest.raises(ContextOverflowError, match="too long"):
        call(replay_chat_model_class(_Overflowing)(calls=[]))
    replaying = _replaying(monkeypatch, tmp_path, mode="replay")
    with pytest.raises(ContextOverflowError, match="too long"):
        again(replaying)
    assert replaying.calls == []


def test_an_answer_another_process_recorded_as_an_overflow_raises_it(monkeypatch, tmp_path):
    set_replay(monkeypatch, "record", tmp_path)

    class _Overtaken(CountingChatModel):
        """Another process meets an overflow on the same call while this one is being answered."""

        def _answer(self, *args, **kwargs):
            with pytest.raises(ContextOverflowError):
                _invoke(replay_chat_model_class(_Overflowing)(calls=[]))
            return super()._answer(*args, **kwargs)

    with pytest.raises(ContextOverflowError, match="too long"):
        _invoke(replay_chat_model_class(_Overtaken)(calls=[]))


@pytest.mark.parametrize("call", _PATHS)
def test_an_overflow_another_process_recorded_as_an_answer_gives_the_answer(monkeypatch, tmp_path, call):
    set_replay(monkeypatch, "record", tmp_path)
    recorded: list[Any] = []

    class _Overtaken(_Overflowing):
        """Another process is answered on the same call while this one meets an overflow."""

        def _answer(self, *args, **kwargs):
            recorded.append(_invoke(replay_chat_model_class(CountingChatModel)(calls=[])))
            return super()._answer(*args, **kwargs)

    answer = call(replay_chat_model_class(_Overtaken)(calls=[]))
    assert answer.content == recorded[0].content
    assert len(files(tmp_path)) == 1


def _summarize(model: Any) -> str:
    middleware = SummarizationMiddleware(model=model, trigger=("messages", 2), keep=("messages", 1))
    history: list[Any] = [HumanMessage(content=f"{number} " + "word " * 200, id=str(number)) for number in range(8)]
    update = middleware.before_model({"messages": history}, Runtime())
    assert update is not None
    return update["messages"][1].content


def test_a_run_that_recovers_from_a_context_overflow_replays(monkeypatch, tmp_path):
    set_replay(monkeypatch, "record", tmp_path)
    recording = replay_chat_model_class(_Overflowing)(calls=[])
    summary = _summarize(recording)
    assert "answer 2" in summary
    assert _summarize(_replaying(monkeypatch, tmp_path, mode="replay")) == summary


def test_a_call_with_no_recording_is_not_retried(monkeypatch, tmp_path, caplog):
    model = _replaying(monkeypatch, tmp_path, mode="replay")
    with caplog.at_level(logging.ERROR), pytest.raises(ModelCallNotRecordedError):
        _summarize(model)
    assert len(caplog.records) == 1


@pytest.mark.parametrize("call", ["invoke", "ainvoke"])
def test_a_call_with_several_answers_is_refused(monkeypatch, tmp_path, call):
    class Several(CountingChatModel):
        def _result(self, text):
            result = super()._result(text)
            return result.model_copy(update={"generations": result.generations * 2})

    set_replay(monkeypatch, "record", tmp_path)
    model = replay_chat_model_class(Several)(calls=[])
    with pytest.raises(ModelReplayUnsupportedError, match="model 'fake-chat' gave 2 answers to one call"):
        asyncio.run(model.ainvoke("hi")) if call == "ainvoke" else model.invoke("hi")
    assert files(tmp_path) == []


def test_an_empty_stream_is_not_recorded(monkeypatch, tmp_path):
    class Silent(CountingChatModel):
        def _chunks(self, text):
            return iter(())

    set_replay(monkeypatch, "record", tmp_path)
    assert list(replay_chat_model_class(Silent)(calls=[])._stream([HumanMessage("hi")])) == []
    assert files(tmp_path) == []


def test_a_vendor_without_async_hooks_is_covered(monkeypatch, tmp_path):
    class SyncOnly(BaseChatModel):
        model: str = "sync-only"
        calls: list = Field(default_factory=list)

        @property
        def _llm_type(self) -> str:
            return "sync-only"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            from langchain_core.outputs import ChatGeneration, ChatResult

            self.calls.append(messages)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(f"answer {len(self.calls)}"))])

    set_replay(monkeypatch, "record", tmp_path)
    model = replay_chat_model_class(SyncOnly)(calls=[])
    assert [call(model).content for call in (_ainvoke, _invoke, _astream, _stream)] == ["answer 1"] * 4
    assert len(model.calls) == 1
