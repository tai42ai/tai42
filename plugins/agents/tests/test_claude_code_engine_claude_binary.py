"""The one binary the engine runs: the SDK's bundled one, and a loud end where it is missing."""

from __future__ import annotations

from importlib import resources
from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.claude_binary import bundled_claude_path


def test_the_path_is_the_sdks_bundled_binary() -> None:
    path = Path(bundled_claude_path())

    assert path.parts[-3:] == ("claude_agent_sdk", "_bundled", "claude")
    assert path.is_file()


def test_an_sdk_that_bundles_no_binary_is_refused_naming_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(resources, "files", lambda package: tmp_path / package)

    with pytest.raises(FileNotFoundError) as raised:
        bundled_claude_path()

    expected = tmp_path / "claude_agent_sdk" / "_bundled" / "claude"
    assert str(raised.value) == f"the Claude Agent SDK bundles no claude binary at {expected}"
