"""The replay's refusal, at build, of a recordings directory that is not there."""

import pytest

from tai42_kit.llm.replay import replay_chat_model_class, replay_embeddings_class

from ._model_replay import CountingChatModel, CountingEmbeddings, set_replay


@pytest.mark.parametrize(
    ("build", "vendor"), [(replay_chat_model_class, CountingChatModel), (replay_embeddings_class, CountingEmbeddings)]
)
def test_replay_refuses_a_missing_directory_at_build(monkeypatch, tmp_path, build, vendor):
    set_replay(monkeypatch, "replay", tmp_path / "absent")
    with pytest.raises(ValueError, match=r"MODEL_REPLAY_DIR '.*absent' is not a directory"):
        build(vendor)
