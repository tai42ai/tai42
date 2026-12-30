"""A runner of two lines in place of the shipped one, for the tests of the launch around it."""

from __future__ import annotations

import pytest

from tai42_skeleton.code_tools import compile as code_compile

RUNNER_BODY = '"""Serves tool.py."""\n\nserve()\n'


@pytest.fixture
def small_runner(monkeypatch: pytest.MonkeyPatch) -> str:
    """The launch's runner is a script block over the answered body."""
    runner = f'# /// script\n# dependencies = ["other==1"]\n# ///\n{RUNNER_BODY}'
    monkeypatch.setattr(code_compile, "shipped_runner", lambda: runner)
    return RUNNER_BODY
