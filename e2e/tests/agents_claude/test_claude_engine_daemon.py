"""The engine's daemon among a session's processes: the one that leads its own group inside a session it does not
lead, whatever process of the listing has ended since."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from typing import Any

import pytest

from . import _claude_support

pytestmark = pytest.mark.needs("no-stack")

_ENGINE = ["python", "-m", "engine.tai_engine"]


@pytest.fixture
def leader() -> Iterator[int]:
    process = subprocess.Popen(["sleep", "60"], process_group=0)
    yield process.pid
    process.kill()
    process.wait()


@pytest.fixture
def ended() -> int:
    process = subprocess.Popen(["true"], process_group=0)
    process.wait()
    return process.pid


def _daemon_of(monkeypatch: pytest.MonkeyPatch, *pids: int) -> int | None:
    listing = [(pid, _ENGINE) for pid in pids]
    monkeypatch.setattr(_claude_support, "session_processes", lambda stack, session_id: listing)
    stack: Any = None
    return _claude_support.engine_daemon(stack, "s")


def test_a_process_that_ended_since_the_listing_is_passed_over(
    monkeypatch: pytest.MonkeyPatch, ended: int, leader: int
) -> None:
    assert _daemon_of(monkeypatch, ended, leader) == leader


def test_no_daemon_is_told_where_the_only_process_has_ended(monkeypatch: pytest.MonkeyPatch, ended: int) -> None:
    assert _daemon_of(monkeypatch, ended) is None
