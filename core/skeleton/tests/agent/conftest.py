"""Shared fixtures and helpers for the synthesized agent ``run`` tool tests."""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from typing import Any

import pytest
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.manifest import Manifest

from .._fakes.mcp_surface import clean_server


@pytest.fixture(autouse=True)
def _tools_cleared_around_every_test(request: pytest.FixtureRequest) -> None:
    """Every test of the package runs on an MCP server cleared of its tools."""
    request.getfixturevalue(clean_server.__name__)


def _plain_tools_manifest(*names: str) -> Manifest:
    return Manifest.model_validate(
        {"tools": [{"title": "tools", "module": "tests.agent._turn_budget_fixtures", "include": list(names)}]}
    )


@pytest.fixture
def set_turn_timeout(monkeypatch: pytest.MonkeyPatch):
    # Set the turn budget via env, drop the settings cache so the accessor rereads it,
    # and drop it again on teardown so the value cannot leak into later tests.
    def _set(value: str) -> None:
        monkeypatch.setenv("TAI_TURN_TIMEOUT_SECONDS", value)
        reset_all_settings()

    yield _set
    reset_all_settings()


def _fixture_flag(module: str, name: str) -> Any:
    # A fixtures module is popped from sys.modules and re-imported on each app_context
    # enter, so a tool/agent that ran mutates the LIVE module object; read the flag off
    # that one, not a stale import binding.
    return getattr(sys.modules[module], name)


def _budget_flag(name: str) -> Any:
    return _fixture_flag("tests.agent._turn_budget_fixtures", name)


class _LogCapture(logging.Handler):
    """Captures each emitted record's FULLY formatted text — message plus the
    exception traceback ``logger.exception`` attaches — so a leaked secret in either
    is detectable."""

    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.texts.append(self.format(record))


class _ManualClock:
    """A loop-time source that can be frozen and advanced by hand.

    Delegates to the real loop clock until :meth:`freeze` pins it, after which it reports
    ``frozen + offset`` and moves only when :meth:`advance` is called. An armed
    ``asyncio.timeout`` deadline computed while pinned therefore cannot elapse until the
    test advances past it deliberately.
    """

    def __init__(self, real: Callable[[], float]) -> None:
        self._real = real
        self._frozen: float | None = None
        self._offset = 0.0

    def __call__(self) -> float:
        base = self._frozen if self._frozen is not None else self._real()
        return base + self._offset

    def freeze(self) -> None:
        self._frozen = self._real()

    def advance(self, seconds: float) -> None:
        self._offset += seconds
