"""The ``MODEL_REPLAY_`` settings group and what each mode asks of its directory."""

import pytest
from pydantic import ValidationError

pytest.importorskip("langgraph")


from tai42_kit.llm.replay import replay_chat_model_class, replay_embeddings_class
from tai42_kit.llm.settings import ModelReplaySettings, model_replay_settings

from ._model_replay import CountingChatModel, CountingEmbeddings, set_replay


def test_replay_is_off_by_default():
    assert model_replay_settings().mode == "off"
    assert model_replay_settings().dir is None


@pytest.mark.parametrize("mode", ["record", "replay"])
def test_a_mode_without_a_directory_is_refused_naming_both(monkeypatch, mode):
    monkeypatch.setenv("MODEL_REPLAY_MODE", mode)
    with pytest.raises(ValidationError, match=rf"MODEL_REPLAY_MODE={mode} needs MODEL_REPLAY_DIR"):
        ModelReplaySettings()


def test_a_mode_change_needs_a_restart():
    assert ModelReplaySettings.reload_class == "excluded"


@pytest.mark.parametrize(
    ("build", "vendor"), [(replay_chat_model_class, CountingChatModel), (replay_embeddings_class, CountingEmbeddings)]
)
def test_replay_refuses_a_missing_directory_at_build(monkeypatch, tmp_path, build, vendor):
    set_replay(monkeypatch, "replay", tmp_path / "absent")
    with pytest.raises(ValueError, match=r"MODEL_REPLAY_DIR '.*absent' is not a directory"):
        build(vendor)
