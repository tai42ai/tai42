"""An embedding model built in a replay mode answers from its recordings on all four hooks."""

import asyncio

import pytest

pytest.importorskip("langgraph")


from tai42_kit.llm.replay import ModelCallNotRecordedError, replay_embeddings_class

from ._model_replay import CountingEmbeddings, files, read_json, set_replay

_HOOKS = {
    "embed_documents": lambda model, **kwargs: model.embed_documents(["a", "b"], **kwargs),
    "aembed_documents": lambda model, **kwargs: asyncio.run(model.aembed_documents(["a", "b"], **kwargs)),
    "embed_query": lambda model, **kwargs: model.embed_query("a", **kwargs),
    "aembed_query": lambda model, **kwargs: asyncio.run(model.aembed_query("a", **kwargs)),
}


def _replaying(monkeypatch, tmp_path, mode="record"):
    set_replay(monkeypatch, mode, tmp_path)
    return replay_embeddings_class(CountingEmbeddings)()


def test_off_returns_the_vendor_class_itself():
    assert replay_embeddings_class(CountingEmbeddings) is CountingEmbeddings


@pytest.mark.parametrize("hook", _HOOKS)
def test_each_hook_records_once_and_replays(monkeypatch, tmp_path, hook):
    recording = _replaying(monkeypatch, tmp_path)
    first = _HOOKS[hook](recording)
    assert _HOOKS[hook](recording) == first
    assert [name for name, _, _ in recording.calls] == [hook]
    replaying = _replaying(monkeypatch, tmp_path, mode="replay")
    assert _HOOKS[hook](replaying) == first
    assert replaying.calls == []
    (path,) = files(tmp_path)
    assert path.parent == tmp_path / "embedding"
    assert read_json(path)["model"] == "fake-embedding"


def test_the_sync_and_async_hooks_share_a_recording(monkeypatch, tmp_path):
    recording = _replaying(monkeypatch, tmp_path)
    assert _HOOKS["embed_query"](recording) == _HOOKS["aembed_query"](recording)
    assert _HOOKS["embed_documents"](recording) == _HOOKS["aembed_documents"](recording)
    assert len(recording.calls) == 2


@pytest.mark.parametrize("hook", _HOOKS)
def test_a_call_keyword_reaches_the_vendor_and_the_key(monkeypatch, tmp_path, hook):
    recording = _replaying(monkeypatch, tmp_path)
    assert _HOOKS[hook](recording, size=2) != _HOOKS[hook](recording)
    assert [kwargs for _, _, kwargs in recording.calls] == [{"size": 2}, {}]


@pytest.mark.parametrize("hook", _HOOKS)
@pytest.mark.parametrize(
    ("small", "large"),
    [({"size": 2}, {"size": 4}), ({"size": None}, {"size": 4}), ({"options": {"cut": 2}}, {"options": {"cut": 4}})],
)
def test_a_setting_that_shapes_the_vectors_is_part_of_the_call(monkeypatch, tmp_path, hook, small, large):
    set_replay(monkeypatch, "record", tmp_path)
    vendor = replay_embeddings_class(CountingEmbeddings, shaped_by=(("size",), ("options", "cut")))
    _HOOKS[hook](vendor(**small))
    other = vendor(**large)
    _HOOKS[hook](other)
    assert len(other.calls) == 1
    assert len(files(tmp_path)) == 2


def test_a_setting_that_does_not_shape_the_vectors_is_not_part_of_the_call(monkeypatch, tmp_path):
    set_replay(monkeypatch, "record", tmp_path)
    vendor = replay_embeddings_class(CountingEmbeddings, shaped_by=(("options", "cut"),))
    vendor(options={"cut": 2, "token": "a"}).embed_query("a")
    other = vendor(options={"cut": 2, "token": "b"})
    other.embed_query("a")
    assert other.calls == []
    (path,) = files(tmp_path)
    assert read_json(path)["request"]["settings"] == {"options.cut": 2}


@pytest.mark.parametrize("hook", _HOOKS)
def test_a_call_with_no_recording_fails_loudly(monkeypatch, tmp_path, hook):
    replaying = _replaying(monkeypatch, tmp_path, mode="replay")
    with pytest.raises(ModelCallNotRecordedError, match="kind embedding, model 'fake-embedding'"):
        _HOOKS[hook](replaying)
    assert replaying.calls == []
    (path,) = files(tmp_path)
    assert path.parent == tmp_path / "misses" / "embedding"
