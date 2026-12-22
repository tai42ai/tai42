"""The host argv the fake provider spawns for an exec's argv."""

from __future__ import annotations

import sys

import pytest

from tai42_e2e_fixtures.sandbox_runner import resolve_launch

pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]


def test_a_bare_python_runs_under_the_server_s_interpreter_and_every_other_argv_as_given() -> None:
    assert resolve_launch(["python3", "-c", "pass"]) == [sys.executable, "-c", "pass"]
    assert resolve_launch(["python", "-m", "engine.main"]) == [sys.executable, "-m", "engine.main"]
    assert resolve_launch(["sh", "-c", "true"]) == ["sh", "-c", "true"]
