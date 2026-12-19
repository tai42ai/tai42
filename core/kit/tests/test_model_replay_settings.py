"""The ``MODEL_REPLAY_`` settings group and what each mode asks of its directory."""

import pytest
from pydantic import ValidationError

from tai42_kit.model_replay_settings import ModelReplaySettings, model_replay_settings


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
