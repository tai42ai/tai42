"""The example environment names the variable the server reads its transport from."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tai42_skeleton.settings.settings import AppArgsSettings

_EXAMPLE = Path(__file__).parents[2] / ".env.example"


def test_the_example_transport_line_sets_the_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    line = re.search(r"^# (\w*TRANSPORT)=http\b", _EXAMPLE.read_text(encoding="utf-8"), re.MULTILINE)
    assert line is not None
    monkeypatch.setenv(line.group(1), "sse")

    assert AppArgsSettings().transport == "sse"
