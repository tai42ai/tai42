"""``settings_env_cleared`` unsets the variables named for its block alone and reads settings fresh
inside it and after it."""

from __future__ import annotations

import os

import pytest

from tai42_kit.settings import testing
from tai42_kit.settings.testing import settings_env_cleared


def test_the_named_variables_are_unset_in_the_block_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    resets: list[str] = []
    monkeypatch.setattr(testing, "reset_all_settings", lambda: resets.append("reset"))
    monkeypatch.setenv("STAND_IN_TOKEN", "secret")
    monkeypatch.delenv("STAND_IN_UNSET", raising=False)
    with settings_env_cleared(["STAND_IN_TOKEN", "STAND_IN_UNSET"]):
        assert "STAND_IN_TOKEN" not in os.environ
        assert resets == ["reset"]
    assert os.environ["STAND_IN_TOKEN"] == "secret"
    assert "STAND_IN_UNSET" not in os.environ
    assert resets == ["reset", "reset"]
