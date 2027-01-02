"""Fixtures and stand-ins shared by the tool dispatch suites."""

from __future__ import annotations

import pytest
from tai42_contract.retry import RetryLevel
from tai42_contract.tools import ClientTool

import tai42_skeleton.runs.chokepoint as chokepoint
from tai42_skeleton.app.build import build_app

from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store

app = build_app()


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> RecordingRunIndexStore:
    """A recording run-index store behind the run chokepoint, every run recorded with no trace."""
    store = install_run_index_store(monkeypatch, RecordingRunIndexStore())
    monkeypatch.setattr(chokepoint, "_safe_trace_id", lambda: None)
    return store


async def client_tool_handle(name: str, *, retry: RetryLevel = RetryLevel.NEVER_REACHED) -> ClientTool:
    """The process app's one client-tool handle for tool ``name``, its calls dispatched at ``retry``."""
    [handle] = await app.tools.get_client_tools([name], retry=retry)
    return handle
