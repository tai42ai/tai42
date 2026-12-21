"""A run-index store that records the run chokepoint's start and terminal writes."""

from __future__ import annotations

import json
from typing import Any

import pytest
from tai42_contract.monitoring import TokenUsage

import tai42_skeleton.runs.chokepoint as chokepoint
from tai42_skeleton.runs.models import RunKind, RunOutcome
from tai42_skeleton.runs.nested_calls import entry_json


class RecordingRunIndexStore:
    """Keeps each start and terminal write as a dict of its arguments, in write order.

    A start holds ``session_id`` and ``turn`` only when the write sets them, and a terminal its ``calls`` as
    their column reads them back.

    ``start_error`` makes every start write raise before it is kept; ``terminal_error`` makes
    every terminal write raise after it is kept.
    """

    def __init__(self, *, start_error: bool = False, terminal_error: bool = False) -> None:
        self.starts: list[dict[str, Any]] = []
        self.terminals: list[dict[str, Any]] = []
        self._start_error = start_error
        self._terminal_error = terminal_error

    @property
    def outcomes(self) -> list[RunOutcome]:
        """The outcome of each terminal write, in write order."""
        return [terminal["outcome"] for terminal in self.terminals]

    async def insert_start(
        self,
        run_id: str,
        *,
        kind: RunKind,
        door: str,
        principal: str | None,
        key: str | None,
        tool_name: str,
        preset_name: str | None,
        preset_version: int | None,
        trace_id: str | None,
        interaction_id: str | None,
        started_at: str,
        session_id: str | None = None,
        turn: int | None = None,
    ) -> None:
        if self._start_error:
            raise RuntimeError("db down")
        start: dict[str, Any] = {
            "run_id": run_id,
            "kind": kind,
            "door": door,
            "principal": principal,
            "key": key,
            "tool_name": tool_name,
            "preset_name": preset_name,
            "preset_version": preset_version,
            "trace_id": trace_id,
            "interaction_id": interaction_id,
            "started_at": started_at,
        }
        if session_id is not None:
            start["session_id"] = session_id
        if turn is not None:
            start["turn"] = turn
        self.starts.append(start)

    async def update_outcome(
        self,
        run_id: str,
        outcome: RunOutcome,
        ended_at: str,
        *,
        error: str | None = None,
        trace_id: str | None = None,
        interaction_id: str | None = None,
        resumed_interactions: list[str] | None = None,
        attempts: list[dict[str, Any]] | None = None,
        connections: list[dict[str, Any]] | None = None,
        calls: list[dict[str, Any]] | None = None,
        usage: TokenUsage | None = None,
    ) -> None:
        self.terminals.append(
            {
                "run_id": run_id,
                "outcome": outcome,
                "error": error,
                "ended_at": ended_at,
                "trace_id": trace_id,
                "interaction_id": interaction_id,
                "resumed_interactions": resumed_interactions,
                "attempts": attempts,
                "connections": connections,
                "calls": None if calls is None else [json.loads(entry_json(entry)) for entry in calls],
                "usage": usage,
            }
        )
        if self._terminal_error:
            raise ConnectionError("db down at terminal write")


def install_run_index_store(
    monkeypatch: pytest.MonkeyPatch, store: RecordingRunIndexStore, *, configured: bool = True
) -> RecordingRunIndexStore:
    """Route the run chokepoint's writes to ``store``, its component store reading as ``configured``."""
    monkeypatch.setattr(chokepoint, "component_store_configured", lambda _component: configured)
    monkeypatch.setattr(chokepoint, "get_run_index_store", lambda: store)
    return store
