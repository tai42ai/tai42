"""What the tool referees read, served to them: one hook, one schedule, or a tool's state records and saves."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.backend import IntervalCadence, ScheduleOwnership, ScheduleRecord

import tai42_skeleton.hooks.cache as hooks_cache
import tai42_skeleton.operations.schedules as schedules_mod
import tai42_skeleton.states.db as states_db
import tai42_skeleton.states.store as states_store

from .owned_records import FixtureRecord, registered_records


def serve_hook(monkeypatch: pytest.MonkeyPatch, target: str, tool_kwargs: dict[str, Any]) -> None:
    """The deployment's hook ``relay-hook``, the only one stored, on ``target`` with ``tool_kwargs``."""

    async def list_hooks() -> dict[str, Any]:
        return {
            "relay-hook": SimpleNamespace(
                name="relay-hook", target_kind="tool", target_name=target, tool_kwargs=tool_kwargs
            )
        }

    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: SimpleNamespace(list_hooks=list_hooks))
    registered_records(monkeypatch, {"hooks": {"relay-hook": FixtureRecord(owner="deployment")}})


def serve_schedule(monkeypatch: pytest.MonkeyPatch, target: str, kwargs: dict[str, Any]) -> None:
    """The deployment's schedule ``nightly``, the only one stored, firing ``target`` with ``kwargs``."""

    async def export() -> list[ScheduleRecord]:
        return [
            ScheduleRecord(
                name="nightly",
                target_kind="tool",
                target_name=target,
                kwargs=kwargs,
                cadence=IntervalCadence(every=30.0),
                paused=False,
                ownership=ScheduleOwnership(owner="deployment", visibility="private", enabled=True, shared_with=None),
            )
        ]

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", export)
    registered_records(monkeypatch, {"schedules": {"nightly": FixtureRecord(owner="deployment")}})


def serve_states(
    monkeypatch: pytest.MonkeyPatch, tool: str, *, records: int, waiting: list[tuple[int, str, str]]
) -> None:
    """A states store with ``records`` records under ``tool`` and the deferred calls ``waiting``."""

    async def outstanding(_self: Any, _targets: list[str]) -> list[Any]:
        return []

    async def counts(_self: Any, _kind: str, names: list[str]) -> dict[str, int]:
        return {name: records for name in names if name == tool and records}

    async def calls(_self: Any, _tools: list[str]) -> list[tuple[int, str, str]]:
        return waiting

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    monkeypatch.setattr(states_store.PostgresStatesStore, "outbox_outstanding_on_targets", outstanding)
    monkeypatch.setattr(states_store.PostgresStatesStore, "count_records_for_targets", counts)
    monkeypatch.setattr(states_store.PostgresStatesStore, "outbox_calls_waiting_on", calls)
