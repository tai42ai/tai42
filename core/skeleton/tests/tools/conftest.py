"""Fixtures and stand-ins shared by the tool dispatch suites."""

from __future__ import annotations

import pytest
from tai42_contract.tools import ClientTool, ToolRetryBackoff, ToolRetryPolicy

import tai42_skeleton.runs.chokepoint as chokepoint
import tai42_skeleton.tools.retry as retry_module
from tai42_skeleton.app.instance import app

from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> RecordingRunIndexStore:
    """A recording run-index store behind the run chokepoint, every run recorded with no trace."""
    store = install_run_index_store(monkeypatch, RecordingRunIndexStore())
    monkeypatch.setattr(chokepoint, "_safe_trace_id", lambda: None)
    return store


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Capture every backoff wait the retry loop would take, without sleeping."""
    recorded: list[float] = []

    async def _capture(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr(retry_module, "_sleep", _capture)
    return recorded


def retry_policy(**overrides: object) -> ToolRetryPolicy:
    """A retry policy of three idempotent attempts backing off from half a second, with ``overrides`` applied."""
    fields: dict[str, object] = {
        "max_attempts": 3,
        "idempotent": True,
        "backoff": ToolRetryBackoff(initial_seconds=0.5, multiplier=2.0, cap_seconds=30.0),
    }
    fields.update(overrides)
    return ToolRetryPolicy.model_validate(fields)


async def client_tool_handle(name: str) -> ClientTool:
    """The process app's one client-tool handle for tool ``name``."""
    [handle] = await app.tools.get_client_tools([name])
    return handle
