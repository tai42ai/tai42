"""A classifier built in a replay mode answers from its recordings."""

import asyncio

import pytest

pytest.importorskip("langgraph")

from langchain_core.runnables import RunnableLambda

from tai42_kit.llm import classifier
from tai42_kit.llm.classifier import ClassifyRequest, ClassifyResponse, NoulAnswer, NoulQuestion
from tai42_kit.llm.replay import ModelCallNotRecordedError, replayed_classifier

from ._model_replay import files, read_json, set_replay
from .test_model_factory import _install_fake_typesafe

_REQUEST = ClassifyRequest(state={"events": ["a"]}, questions={"flag": NoulQuestion(instructions="Is this an alert?")})


def _invoke(runnable):
    return runnable.invoke(_REQUEST)


def _ainvoke(runnable):
    return asyncio.run(runnable.ainvoke(_REQUEST))


def _counting():
    calls = []

    def answer(request: ClassifyRequest) -> ClassifyResponse:
        calls.append(request)
        return ClassifyResponse(
            model="m-dated", answers={"flag": NoulAnswer(type="noul", noul=len(calls) / 10)}, request_id="req"
        )

    return RunnableLambda(answer), calls


def test_off_returns_the_pipeline_itself():
    pipeline, _ = _counting()
    assert replayed_classifier(pipeline, model="m", response_type=ClassifyResponse) is pipeline


@pytest.mark.parametrize("call", [_invoke, _ainvoke])
def test_record_calls_live_once_and_replay_never(monkeypatch, tmp_path, call):
    set_replay(monkeypatch, "record", tmp_path)
    pipeline, calls = _counting()
    recording = replayed_classifier(pipeline, model="m", response_type=ClassifyResponse)
    first = call(recording)
    assert first == call(recording)
    assert isinstance(first, ClassifyResponse)
    set_replay(monkeypatch, "replay", tmp_path)
    assert call(replayed_classifier(pipeline, model="m", response_type=ClassifyResponse)) == first
    assert calls == [_REQUEST]
    (path,) = files(tmp_path)
    assert path.parent == tmp_path / "classifier"
    assert read_json(path)["request"]["input"] == _REQUEST.model_dump(mode="json")


@pytest.mark.parametrize("call", [_invoke, _ainvoke])
def test_a_call_with_no_recording_fails_loudly(monkeypatch, tmp_path, call):
    set_replay(monkeypatch, "replay", tmp_path)
    pipeline, calls = _counting()
    with pytest.raises(ModelCallNotRecordedError, match="kind classifier, model 'm'"):
        call(replayed_classifier(pipeline, model="m", response_type=ClassifyResponse))
    assert calls == []
    (path,) = files(tmp_path)
    assert path.parent == tmp_path / "misses" / "classifier"


def test_the_built_classifier_answers_from_its_recording(monkeypatch, tmp_path, noop_monitoring):
    _install_fake_typesafe(monkeypatch, "langchain_typesafe", "TypeSafeClassifier")
    set_replay(monkeypatch, "record", tmp_path)
    recorded = classifier._build_classifier("typesafe", model="m").invoke(_REQUEST)
    set_replay(monkeypatch, "replay", tmp_path)
    assert classifier._build_classifier("typesafe", model="m").invoke(_REQUEST) == recorded
    with pytest.raises(ModelCallNotRecordedError, match="model 'other'"):
        classifier._build_classifier("typesafe", model="other").invoke(_REQUEST)
