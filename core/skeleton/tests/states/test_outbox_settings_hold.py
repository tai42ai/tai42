"""The outbox's deferred-call run and failure record hold no state-store settings across an await.

``run_calls`` and ``_attempt_failed`` run inside root tasks that can outlive the settings
generation that started them (a deferred call runs for as long as its call takes). Each reads
its configuration through the cached accessor at the point of use and keeps only the values it
needs, so a run suspended while a reload retires the settings generation keeps no retired
``StatesSettings`` alive for the stale-settings sweep to report. Each case parks the coroutine at
an await through the REAL cached accessor, retires the generation the way the reload's retire
step does (advance the epoch, reset, sweep), then lets it finish.
"""

from __future__ import annotations

from collections.abc import Coroutine
from types import SimpleNamespace
from typing import Any

import pytest

from tai42_skeleton.states.outbox import apply as apply_mod
from tai42_skeleton.states.store.store import PostgresStatesStore

from .._fakes.configuration_race import Pause
from .._settings_hold import held_while_parked


@pytest.fixture
def gate() -> Pause:
    return Pause()


async def test_run_calls_suspended_in_its_deferred_call_holds_no_retired_settings(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, gate: Pause
) -> None:
    row = SimpleNamespace(id=1, calls=[object()], calls_done=0)
    leases: list[float] = []

    class _Store:
        async def outbox_claim_calls(self, row_id: int, me: str, lease: float) -> Any:
            return ("pending", row)

    async def _call_running(store: Any, claimed: Any, previous: str, claim: str, lease: float) -> None:
        leases.append(lease)
        await gate()

    monkeypatch.setattr(apply_mod, "_run_under_claim", _call_running)
    service: Any = SimpleNamespace(_store=_Store())

    held = await held_while_parked(
        lambda: apply_mod.run_calls(service, 1),
        gate,
        caplog,
        held_types=(".StatesSettings",),
    )

    assert held == []
    assert "StatesSettings" not in caplog.text
    assert leases == [apply_mod.states_settings().outbox_claim_lease_seconds]


async def test_a_failure_record_suspended_on_the_store_holds_no_retired_settings(
    caplog: pytest.LogCaptureFixture, gate: Pause
) -> None:
    recorded: list[dict[str, Any]] = []

    class _Store(PostgresStatesStore):
        async def outbox_record_failure(self, row_id: int, **kwargs: Any) -> tuple[Any, int, float]:
            recorded.append(kwargs)
            await gate()
            return ("pending", 1, 1.0)

    def door() -> Coroutine[Any, Any, Any]:
        return apply_mod._attempt_failed(_Store(), 1, "records", RuntimeError("boom"), claim=None)

    held = await held_while_parked(door, gate, caplog, held_types=(".StatesSettings",))

    assert held == []
    assert "StatesSettings" not in caplog.text
    settings = apply_mod.states_settings()
    assert recorded[0]["max_attempts"] == settings.outbox_max_attempts
    assert recorded[0]["retry_base_seconds"] == settings.outbox_retry_base_seconds
    assert recorded[0]["retry_cap_seconds"] == settings.outbox_retry_cap_seconds
