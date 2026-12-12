"""The recordings on disk: one immutable file per call, the first published answer wins."""

import json
import os
import threading

import pytest

pytest.importorskip("langgraph")


from tai42_kit.llm.replay import ModelCallNotRecordedError, ModelReplayFormatError
from tai42_kit.llm.replay import _store as store_module
from tai42_kit.llm.replay._calls import ReplayCalls
from tai42_kit.llm.replay._key import embedding_projection, key_of
from tai42_kit.llm.replay._store import ReplayStore
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until_blocking

from ._model_replay import files, read_json

_PROJECTION = embedding_projection("m", "query", ["text"], {}, {})
_KEY = key_of(_PROJECTION)


def test_a_published_response_is_read_back_equal(tmp_path):
    store = ReplayStore(tmp_path)
    assert store.read("embedding", _KEY) is None
    published = store.publish(_KEY, _PROJECTION, {"vectors": [[0.1, 2.0]]})
    assert published == {"vectors": [[0.1, 2.0]]}
    assert store.read("embedding", _KEY) == published
    path = tmp_path / "embedding" / f"{_KEY}.json"
    assert files(tmp_path) == [path]
    assert read_json(path) == {
        "version": 1,
        "kind": "embedding",
        "model": "m",
        "key": _KEY,
        "request": _PROJECTION,
        "response": {"vectors": [[0.1, 2.0]]},
    }


def test_files_get_the_mode_the_process_gives_new_files(tmp_path):
    store = ReplayStore(tmp_path)
    umask = os.umask(0o027)
    try:
        store.publish(_KEY, _PROJECTION, {"vectors": []})
        store.write_miss(_KEY, _PROJECTION)
    finally:
        os.umask(umask)
    assert [path.stat().st_mode & 0o777 for path in files(tmp_path)] == [0o640, 0o640]


def test_concurrent_writers_all_get_the_first_published_answer(tmp_path):
    barrier = threading.Barrier(8)
    answers = []

    def write(number: int) -> None:
        barrier.wait(WAIT_TIMEOUT_S)
        answers.append(ReplayStore(tmp_path).publish(_KEY, _PROJECTION, {"vectors": [[float(number)]]}))

    threads = [threading.Thread(target=write, args=(number,)) for number in range(8)]
    for thread in threads:
        thread.start()
    poll_until_blocking(lambda: not any(thread.is_alive() for thread in threads))

    (path,) = files(tmp_path)
    assert answers == [read_json(path)["response"]] * 8


def test_a_response_json_cannot_render_leaves_no_file(tmp_path):
    with pytest.raises(TypeError):
        ReplayStore(tmp_path).publish(_KEY, _PROJECTION, {"vectors": object()})
    assert files(tmp_path) == []


def test_a_file_of_another_version_is_refused_naming_it(tmp_path):
    store = ReplayStore(tmp_path)
    store.publish(_KEY, _PROJECTION, {"vectors": [[1.0]]})
    (path,) = files(tmp_path)
    path.write_text(json.dumps({**read_json(path), "version": 2}), encoding="utf-8")
    with pytest.raises(ModelReplayFormatError, match=f"{_KEY}.json"):
        store.read("embedding", _KEY)


def test_a_miss_is_raised_when_its_request_cannot_be_written(tmp_path, monkeypatch, caplog):
    denied = PermissionError("read-only")

    def refuse(*args, **kwargs):
        raise denied

    monkeypatch.setattr(store_module.os, "link", refuse)
    with pytest.raises(ModelCallNotRecordedError, match="the request could not be written") as caught:
        ReplayCalls("replay", ReplayStore(tmp_path)).open(_PROJECTION)
    assert caught.value.__cause__ is denied
    (record,) = [record for record in caplog.records if record.levelname == "ERROR"]
    assert "read-only" in record.getMessage()
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == []


def test_a_repeated_miss_keeps_one_request_file(tmp_path):
    calls = ReplayCalls("replay", ReplayStore(tmp_path))
    for _ in range(2):
        with pytest.raises(ModelCallNotRecordedError):
            calls.open(_PROJECTION)
    (path,) = files(tmp_path)
    assert path == tmp_path / "misses" / "embedding" / f"{_KEY}.json"
    assert read_json(path) == _PROJECTION
