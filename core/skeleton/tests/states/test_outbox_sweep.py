"""The outbox sweep's lifecycle, offline: start, restart, the epoch's cancel, a failing pass, the gauges, shutdown.

The store and the applies are stand-ins, so the loop, the gauges and the shutdown grace are proven on their own.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_kit.time_testing import park_until, poll_until

from tai42_skeleton.app import epoch as epoch_mod
from tai42_skeleton.states.outbox import sweep as sweep_mod
from tai42_skeleton.states.outbox.apply import in_flight_tasks, spawn_tracked
from tai42_skeleton.states.outbox.metrics import outbox_metrics


@pytest.fixture(autouse=True)
def _no_task_left(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(sweep_mod, "_stopping", False)
    yield
    task = sweep_mod._sweep_task
    if task is not None:
        task.cancel()
    sweep_mod._sweep_task = None


def _settings(monkeypatch: pytest.MonkeyPatch, *, interval: float = 0.01, grace: float = 0.05) -> None:
    values = SimpleNamespace(outbox_sweep_seconds=interval, outbox_shutdown_grace_seconds=grace)
    monkeypatch.setattr(sweep_mod, "states_settings", lambda: values)
    monkeypatch.setattr(sweep_mod.states_db, "states_store_configured", lambda: True)


def test_the_sweep_does_not_start_while_the_store_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweep_mod.states_db, "states_store_configured", lambda: False)
    sweep_mod.start_state_outbox_sweep()
    assert sweep_mod._sweep_task is None


async def test_a_failing_pass_is_logged_and_counted_and_the_loop_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(epoch_mod, "current_epoch_or_none", lambda: None)
    passes: list[int] = []

    async def _pass() -> None:
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("store unreachable")

    monkeypatch.setattr(sweep_mod, "sweep_pass", _pass)
    errors = outbox_metrics().sweep_errors
    before = errors._value.get()
    with caplog.at_level(logging.ERROR, logger=sweep_mod.__name__):
        sweep_mod.start_state_outbox_sweep()
        await poll_until(lambda: len(passes) >= 3)
    assert errors._value.get() == before + 1
    assert "sweep pass failed" in caplog.text
    await sweep_mod.stop_state_outbox_sweep()
    assert sweep_mod._sweep_task is None


async def test_a_restart_cancels_the_previous_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, interval=60)
    monkeypatch.setattr(epoch_mod, "current_epoch_or_none", lambda: None)
    sweep_mod.start_state_outbox_sweep()
    first = sweep_mod._sweep_task
    assert first is not None
    sweep_mod.start_state_outbox_sweep()
    await asyncio.sleep(0)
    assert first.cancelled()
    assert sweep_mod._sweep_task is not first


async def test_the_current_epoch_cancels_the_sweep_it_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, interval=60)
    cancels: list[Callable[[], Awaitable[None]]] = []
    monkeypatch.setattr(
        epoch_mod, "current_epoch_or_none", lambda: SimpleNamespace(register_periodic_loop=cancels.append)
    )
    sweep_mod.start_state_outbox_sweep()
    task = sweep_mod._sweep_task
    assert task is not None
    (cancel,) = cancels
    await cancel()
    assert task.cancelled()
    # A second retire of the same generation finds the task done and does nothing.
    await cancel()


def test_a_sweep_task_that_died_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    died = SimpleNamespace(cancelled=lambda: False, exception=lambda: RuntimeError("boom"))
    cancelled = SimpleNamespace(cancelled=lambda: True, exception=lambda: None)
    with caplog.at_level(logging.ERROR, logger=sweep_mod.__name__):
        sweep_mod._on_sweep_done(cancelled)  # type: ignore[arg-type]
        assert "died" not in caplog.text
        sweep_mod._on_sweep_done(died)  # type: ignore[arg-type]
    assert "the sweep task died unexpectedly" in caplog.text


async def test_shutdown_with_every_apply_finished_in_the_grace_logs_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _settings(monkeypatch, grace=5)
    quick = spawn_tracked(asyncio.sleep(0), name="tai-states-outbox-quick")
    with caplog.at_level(logging.WARNING, logger=sweep_mod.__name__):
        await sweep_mod.stop_state_outbox_sweep()
    assert quick.done()
    assert caplog.text == ""


async def test_shutdown_waits_for_a_task_that_one_in_flight_starts_meanwhile(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _settings(monkeypatch, grace=5)
    told: list[str] = []

    async def _tell() -> None:
        await asyncio.sleep(0.05)
        told.append("failed")

    async def _failing_apply() -> None:
        await asyncio.sleep(0)
        spawn_tracked(_tell(), name="tai-states-outbox-failed-1")

    spawn_tracked(_failing_apply(), name="tai-states-outbox-apply-1")
    with caplog.at_level(logging.WARNING, logger=sweep_mod.__name__):
        await sweep_mod.stop_state_outbox_sweep()
    assert told == ["failed"]
    assert in_flight_tasks() == set()
    assert caplog.text == ""


async def test_shutdown_waits_the_grace_then_cancels_and_names_what_is_left_and_none_stays_tracked(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _settings(monkeypatch, grace=0.2)

    async def _stuck() -> None:
        await asyncio.Event().wait()

    quick = spawn_tracked(asyncio.sleep(0), name="tai-states-outbox-quick")
    stuck = spawn_tracked(_stuck(), name="tai-states-outbox-stuck")
    with caplog.at_level(logging.WARNING, logger=sweep_mod.__name__):
        await sweep_mod.stop_state_outbox_sweep()
    assert quick.done()
    assert not quick.cancelled()
    assert stuck.cancelled()
    assert "shutdown cancelled 1 in-flight pending-save task(s)" in caplog.text
    assert "tai-states-outbox-stuck" in caplog.text
    assert in_flight_tasks() == set()


async def test_a_pass_applies_the_due_rows_runs_the_due_calls_and_sets_the_gauges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oldest = datetime.now(UTC) - timedelta(seconds=120)

    class _Store:
        async def outbox_due_pending(self, limit: int) -> list[int]:
            return [1, 2]

        async def outbox_due_calls(self, limit: int) -> list[int]:
            return [3]

        async def outbox_status_counts(self) -> list[tuple[str, int, datetime | None]]:
            return [("failed", 4, oldest), ("calls", 1, datetime.now(UTC)), ("awaiting_outcome", 2, None)]

    service = SimpleNamespace(_store=_Store())
    applied: list[int] = []
    called: list[int] = []

    async def _apply(svc: Any, row_id: int) -> None:
        applied.append(row_id)

    async def _calls(svc: Any, row_id: int) -> None:
        called.append(row_id)

    monkeypatch.setattr(sweep_mod, "live_states_service", lambda: service)
    monkeypatch.setattr(sweep_mod, "apply_row", _apply)
    monkeypatch.setattr(sweep_mod, "run_calls", _calls)
    await sweep_mod.sweep_pass()
    await asyncio.gather(*in_flight_tasks())
    assert applied == [1, 2]
    assert called == [3]
    metrics = outbox_metrics()
    assert metrics.rows.labels("failed")._value.get() == 4
    assert metrics.rows.labels("awaiting_outcome")._value.get() == 2
    assert metrics.rows.labels("pending")._value.get() == 0
    assert metrics.oldest_age_seconds._value.get() >= 120


def _calls_store(due: Callable[[], list[int]]) -> type:
    """A service class over a store with no pending row, its due calls read from ``due``."""

    class _Store:
        async def outbox_due_pending(self, limit: int) -> list[int]:
            return []

        async def outbox_due_calls(self, limit: int) -> list[int]:
            return due()

        async def outbox_status_counts(self) -> list[tuple[str, int, datetime | None]]:
            return []

    class _Service:
        _store = _Store()

    return _Service


async def test_one_calls_round_runs_at_a_time_and_reads_the_live_service_for_each_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generation = _calls_store(lambda: [1, 2])
    live = [generation()]
    monkeypatch.setattr(sweep_mod, "live_states_service", lambda: live[-1])
    gate = asyncio.Event()
    ran: list[tuple[int, int]] = []

    async def _calls(svc: Any, row_id: int) -> None:
        ran.append((live.index(svc), row_id))
        await park_until(gate)

    monkeypatch.setattr(sweep_mod, "run_calls", _calls)
    await sweep_mod.sweep_pass()
    await poll_until(lambda: bool(ran))
    await sweep_mod.sweep_pass()
    (calls_round,) = in_flight_tasks()
    live.append(generation())
    gate.set()
    await calls_round
    assert ran == [(0, 1), (1, 2)]
    await sweep_mod.sweep_pass()
    await asyncio.gather(*in_flight_tasks())
    assert ran[2:] == [(1, 1), (1, 2)]


async def test_a_calls_round_that_raises_is_logged_and_counted_and_the_next_pass_starts_another(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = _calls_store(lambda: [1])()
    monkeypatch.setattr(sweep_mod, "live_states_service", lambda: service)
    ran: list[int] = []

    async def _calls(svc: Any, row_id: int) -> None:
        ran.append(row_id)
        if len(ran) == 1:
            raise RuntimeError("store unreachable")

    monkeypatch.setattr(sweep_mod, "run_calls", _calls)
    errors = outbox_metrics().sweep_errors
    before = errors._value.get()
    with caplog.at_level(logging.ERROR, logger=sweep_mod.__name__):
        await sweep_mod.sweep_pass()
        await asyncio.gather(*in_flight_tasks())
    assert errors._value.get() == before + 1
    assert "calls round failed" in caplog.text
    await sweep_mod.sweep_pass()
    await asyncio.gather(*in_flight_tasks())
    assert ran == [1, 1]


async def test_a_started_sweep_runs_calls_again_after_a_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch)
    monkeypatch.setattr(epoch_mod, "current_epoch_or_none", lambda: None)
    service = _calls_store(lambda: [1])()
    monkeypatch.setattr(sweep_mod, "live_states_service", lambda: service)
    ran: list[int] = []

    async def _calls(svc: Any, row_id: int) -> None:
        ran.append(row_id)

    monkeypatch.setattr(sweep_mod, "run_calls", _calls)
    await sweep_mod.stop_state_outbox_sweep()
    await sweep_mod.sweep_pass()
    await asyncio.gather(*in_flight_tasks())
    assert ran == []
    sweep_mod.start_state_outbox_sweep()
    await poll_until(lambda: bool(ran))
    await sweep_mod.stop_state_outbox_sweep()


async def test_a_pass_over_an_empty_outbox_reports_no_age(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Store:
        async def outbox_due_pending(self, limit: int) -> list[int]:
            return []

        async def outbox_due_calls(self, limit: int) -> list[int]:
            return []

        async def outbox_status_counts(self) -> list[tuple[str, int, datetime | None]]:
            return []

    monkeypatch.setattr(sweep_mod, "live_states_service", lambda: SimpleNamespace(_store=_Store()))
    await sweep_mod.sweep_pass()
    assert outbox_metrics().oldest_age_seconds._value.get() == 0.0


def _status_counts_store(counts: list[tuple[str, int, datetime | None]]) -> SimpleNamespace:
    class _Store:
        async def outbox_due_pending(self, limit: int) -> list[int]:
            return []

        async def outbox_due_calls(self, limit: int) -> list[int]:
            return []

        async def outbox_status_counts(self) -> list[tuple[str, int, datetime | None]]:
            return counts

    return SimpleNamespace(_store=_Store())


async def test_rows_held_for_their_turns_reply_report_no_age(monkeypatch: pytest.MonkeyPatch) -> None:
    # A held row is not yet applicable, so the store reports no age for it.
    service = _status_counts_store([("parked", 1, None), ("awaiting_outcome", 1, None)])
    monkeypatch.setattr(sweep_mod, "live_states_service", lambda: service)
    await sweep_mod.sweep_pass()
    metrics = outbox_metrics()
    assert metrics.oldest_age_seconds._value.get() == 0.0
    assert metrics.rows.labels("parked")._value.get() == 1
    assert metrics.rows.labels("awaiting_outcome")._value.get() == 1


async def test_an_old_pending_row_beside_held_rows_still_reports_its_age(monkeypatch: pytest.MonkeyPatch) -> None:
    pending_since = datetime.now(UTC) - timedelta(seconds=120)
    service = _status_counts_store([("parked", 1, None), ("awaiting_outcome", 1, None), ("pending", 1, pending_since)])
    monkeypatch.setattr(sweep_mod, "live_states_service", lambda: service)
    await sweep_mod.sweep_pass()
    age = outbox_metrics().oldest_age_seconds._value.get()
    assert 120 <= age < 3600


def test_the_live_service_is_the_built_apps_and_none_is_built_is_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.app import instance
    from tai42_skeleton.states.outbox import drain as drain_mod

    service = object()
    monkeypatch.setattr(instance, "built_app", lambda: SimpleNamespace(_states_service=service))
    assert drain_mod.live_states_service() is service
    monkeypatch.setattr(instance, "built_app", lambda: None)
    with pytest.raises(RuntimeError, match="the states outbox runs inside the app; no app is built"):
        drain_mod.live_states_service()
