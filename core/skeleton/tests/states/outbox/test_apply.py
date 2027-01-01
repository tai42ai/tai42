"""Applying a pending save on real Postgres: one transaction, per-key FIFO, held rows, failures, the loud path."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from psycopg.errors import AdminShutdown
from tai42_contract.monitoring import TraceContext
from tai42_contract.states.errors import StatePendingSaveFailedError
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.time_testing import park_until

from tai42_skeleton.app import instance
from tai42_skeleton.states.db import STATES_COMPONENT
from tai42_skeleton.states.outbox import enqueue as enqueue_mod
from tai42_skeleton.states.outbox import loud as loud_mod
from tai42_skeleton.states.outbox.apply import apply_row
from tai42_skeleton.states.outbox.keys import record_key
from tai42_skeleton.states.outbox.metrics import outbox_metrics
from tai42_skeleton.states.outbox.tasks import in_flight_tasks

from ..._refused_characters import refused_characters
from ..conftest import REAL_POSTGRES_FIXTURES, ProbeKind
from .conftest import OutboxBed, execute, set_states_env

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]


_REAL_DISPATCH = enqueue_mod.dispatch_pending_save


def _set(field: str, value: Any) -> dict[str, Any]:
    return {"op": "set", "path": [field], "value": value}


async def test_the_records_and_the_rows_removal_commit_together(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await bed.enqueue(bed.write(bed.subject(), [_set("n", 1)]))
    real_finish = bed.svc._store.outbox_finish_records

    async def _kill_then_finish(conn: Any, row_id: int, *, has_calls: bool) -> None:
        # The connection dies between the record write and the commit.
        await conn.execute("SELECT pg_terminate_backend(pg_backend_pid())")
        await real_finish(conn, row_id, has_calls=has_calls)

    monkeypatch.setattr(bed.svc._store, "outbox_finish_records", _kill_then_finish)
    outcome = await apply_row(bed.svc, row)
    assert outcome.outcome == "retry"  # a lost connection is transient
    assert outcome.error is not None
    assert "terminating connection due to administrator command" in str(outcome.error)
    assert await bed.status(row) == "pending"
    assert await execute("SELECT data FROM state_records WHERE state = %s", (bed.state,)) == []
    monkeypatch.setattr(bed.svc._store, "outbox_finish_records", real_finish)
    await execute("UPDATE state_outbox SET next_attempt_at = NULL WHERE id = %s", (row,))
    assert (await apply_row(bed.svc, row)).outcome == "applied"
    assert await bed.status(row) is None
    assert await execute("SELECT data FROM state_records WHERE state = %s", (bed.state,)) == [({"n": 1},)]


async def test_a_key_lock_held_past_the_lock_timeout_is_contended_and_spends_no_attempt(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.2")
    row = await bed.enqueue(bed.write(bed.subject(), [_set("n", 1)]))
    lock_waits = outbox_metrics().lock_waits._value.get()
    async with (
        client_ctx(PostgresClient, component_store_settings(STATES_COMPONENT)) as pool,
        pool.connection() as holder,
    ):
        await holder.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (record_key(bed.state, bed.subject()),)
        )
        outcome = await apply_row(bed.svc, row)
        assert not pool.closed
    assert outcome.outcome == "contended"
    assert outbox_metrics().lock_waits._value.get() == lock_waits + 1
    assert await execute("SELECT status, attempts FROM state_outbox WHERE id = %s", (row,)) == [("pending", 0)]
    assert (await apply_row(bed.svc, row)).outcome == "applied"


async def test_two_rows_on_one_subject_apply_in_id_order_whatever_the_arrival(bed: OutboxBed) -> None:
    first, second = await bed.enqueue_together(
        [bed.write(bed.subject(), [_set("n", 1)])], [bed.write(bed.subject(), [_set("n", 2)])]
    )
    # The newer row is driven first and concurrently with the older one.
    outcomes = await asyncio.gather(apply_row(bed.svc, second), apply_row(bed.svc, first))
    assert {o.outcome for o in outcomes} <= {"applied", "not_pending"}
    rows = await execute("SELECT paths, run_id FROM state_writes WHERE state = %s ORDER BY id", (bed.state,))
    assert len(rows) == 2
    assert await execute("SELECT data FROM state_records WHERE state = %s", (bed.state,)) == [({"n": 2},)]
    assert await bed.status(first) is None
    assert await bed.status(second) is None


async def test_an_older_failed_row_holds_a_newer_one_sharing_a_record_key(bed: OutboxBed) -> None:
    held_by, newer = await bed.enqueue_together(
        [bed.write(bed.subject("A"), [_set("n", 1)])],
        [bed.write(bed.subject("A"), [_set("n", 2)]), bed.write(bed.subject("B"), [_set("n", 3)])],
    )
    await bed.fail(held_by)
    outcome = await apply_row(bed.svc, newer)
    assert outcome.outcome == "held"
    assert outcome.held_by == held_by
    assert await bed.status(newer) == "pending"
    assert await execute("SELECT data FROM state_records WHERE state = %s", (bed.state,)) == []


async def test_a_chain_behind_a_failed_row_is_held_by_the_failed_row(bed: OutboxBed) -> None:
    failed, middle, last = await bed.enqueue_together(
        [bed.write(bed.subject("A"), [_set("n", 1)])],
        [bed.write(bed.subject("A"), [_set("n", 2)]), bed.write(bed.subject("B"), [_set("n", 2)])],
        [bed.write(bed.subject("B"), [_set("n", 3)])],
    )
    await bed.fail(failed)
    outcome = await apply_row(bed.svc, last)
    assert (outcome.outcome, outcome.held_by) == ("held", failed)
    assert await bed.status(middle) == "pending"
    assert await bed.status(last) == "pending"


async def _make_due(row_id: int) -> None:
    """End the backoff of a pending row; a failed one has none."""
    await execute(
        "UPDATE state_outbox SET next_attempt_at = clock_timestamp() WHERE id = %s AND status = 'pending'", (row_id,)
    )


async def _database_clock() -> float:
    return (await execute("SELECT extract(epoch FROM clock_timestamp())::float8", ()))[0][0]


async def test_a_transient_failure_backs_off_and_the_last_attempt_fails_the_row(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_MAX_ATTEMPTS="2", STATES_OUTBOX_RETRY_BASE_SECONDS="10")
    row = await bed.enqueue(bed.write(bed.subject(), [_set("n", 1)]))

    async def _lost(*args: Any, **kwargs: Any) -> Any:
        raise AdminShutdown("connection lost")

    monkeypatch.setattr(bed.svc, "_commit_writes", _lost)
    before = await _database_clock()
    assert (await apply_row(bed.svc, row)).outcome == "retry"
    after = await _database_clock()
    (attempts, due, status, last_error) = (
        await execute(
            "SELECT attempts, extract(epoch FROM next_attempt_at)::float8, status, last_error "
            "FROM state_outbox WHERE id = %s",
            (row,),
        )
    )[0]
    assert (attempts, status) == (1, "pending")
    # The first retry is due one base backoff after the failure, read on the database's own clock.
    assert before + 10 <= due <= after + 10
    assert "connection lost" in last_error  # the pooled client reports the lost connection
    await _make_due(row)
    assert (await apply_row(bed.svc, row)).outcome == "failed"
    assert (await execute("SELECT status, failed_phase, attempts FROM state_outbox WHERE id = %s", (row,)))[0] == (
        "failed",
        "records",
        2,
    )


async def test_records_applied_after_a_failed_attempt_leave_no_error_on_the_calls(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await bed.enqueue(bed.write(bed.subject(), [_set("n", 1)]), calls=(("echo", {}),))

    async def _slow(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError("records")

    with monkeypatch.context() as patched:
        patched.setattr(bed.svc, "_commit_writes", _slow)
        assert (await apply_row(bed.svc, row)).outcome == "retry"
    state = "SELECT status, attempts, last_error FROM state_outbox WHERE id = %s"
    assert await execute(state, (row,)) == [("pending", 1, "TimeoutError: records")]
    await _make_due(row)
    assert (await apply_row(bed.svc, row)).outcome == "applied"
    assert await execute(state, (row,)) == [("calls", 0, None)]
    assert probe.applied == []


@refused_characters
async def test_an_attempt_whose_error_text_the_column_refuses_is_counted_with_those_characters_replaced(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, text: str, held: str
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_MAX_ATTEMPTS="2")
    row = await bed.enqueue(bed.write(bed.subject(), [_set("n", 1)]))

    async def _unanswered(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError(text)

    monkeypatch.setattr(bed.svc, "_commit_writes", _unanswered)
    for attempts, outcome, status in ((1, "retry", "pending"), (2, "failed", "failed")):
        assert (await apply_row(bed.svc, row)).outcome == outcome
        assert await execute("SELECT attempts, status, last_error FROM state_outbox WHERE id = %s", (row,)) == [
            (attempts, status, f"TimeoutError: {held}")
        ]
        await _make_due(row)


async def test_a_deterministic_failure_fails_the_row_loudly_on_every_channel(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    notified: list[str] = []
    emitted: list[tuple[str, dict[str, Any]]] = []

    async def _notify(message: str, *, save_id: int, run_id: str | None) -> None:
        notified.append(message)

    class _Hooks:
        async def on_event(self, *, topic: str, payload: dict[str, Any], about: object = None) -> None:
            emitted.append((topic, payload))

    monkeypatch.setattr(loud_mod, "notify_failed_save", _notify)
    monkeypatch.setattr("tai42_skeleton.hooks.manager_reach._hooks_manager_reader", lambda: _Hooks())
    failed_before = outbox_metrics().failed.labels("records")._value.get()
    row = await bed.enqueue_refused()
    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.states.outbox.loud"):
        outcome = await apply_row(bed.svc, row)
    assert outcome.outcome == "failed"
    assert f"pending save {row} failed in its records phase" in caplog.text
    last_error = (await execute("SELECT last_error FROM state_outbox WHERE id = %s", (row,)))[0][0]
    assert notified == [
        "A pending state save failed; its subjects are held until it is retried or discarded. "
        + f"Save {row}, run -, phase records: {last_error}"
    ]
    assert [topic for topic, _payload in emitted] == ["states_outbox_save_failed"]
    payload = emitted[0][1]
    assert payload["save_id"] == str(row)
    assert payload["phase"] == "records"
    assert payload["error_kind"] == "bad_input"
    assert outbox_metrics().failed.labels("records")._value.get() == failed_before + 1


async def test_a_save_refused_inline_is_reported_failed_and_never_as_left_to_the_sweep(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def _notify(message: str, *, save_id: int, run_id: str | None) -> None:
        return None

    monkeypatch.setattr(loud_mod, "notify_failed_save", _notify)
    monkeypatch.setattr(instance, "on_serving_loop", lambda: False)
    row = await bed.enqueue_refused()
    with caplog.at_level(logging.INFO, logger="tai42_skeleton.states.outbox"):
        await _REAL_DISPATCH(bed.svc, row, has_records=True, has_calls=False)
    assert await bed.status(row) == "failed"
    assert f"pending save {row} failed in its records phase" in caplog.text
    assert "left to the next sweep pass" not in caplog.text


async def test_a_reader_meeting_a_failing_save_on_the_serving_loop_is_refused_before_the_hooks_run(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()
    emitted: list[str] = []

    class _GatedHooks:
        async def on_event(self, *, topic: str, payload: dict[str, Any], about: object = None) -> None:
            await park_until(gate)
            emitted.append(topic)

    async def _notify(message: str, *, save_id: int, run_id: str | None) -> None:
        return None

    monkeypatch.setattr(loud_mod, "notify_failed_save", _notify)
    monkeypatch.setattr("tai42_skeleton.hooks.manager_reach._hooks_manager_reader", lambda: _GatedHooks())
    monkeypatch.setattr(instance, "on_serving_loop", lambda: True)
    row = await bed.enqueue_refused()
    with pytest.raises(StatePendingSaveFailedError, match=f"has a failed pending save {row}"):
        await bed.svc.read(bed.state, bed.subject())
    assert emitted == []  # the hook fan-out runs in its own root task, never on the reader's wait
    gate.set()
    await asyncio.gather(*in_flight_tasks())
    assert emitted == ["states_outbox_save_failed"]


async def test_off_the_serving_loop_the_failure_event_is_emitted_inline(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    emitted: list[str] = []

    class _Hooks:
        async def on_event(self, *, topic: str, payload: dict[str, Any], about: object = None) -> None:
            emitted.append(topic)

    async def _notify(message: str, *, save_id: int, run_id: str | None) -> None:
        return None

    monkeypatch.setattr(loud_mod, "notify_failed_save", _notify)
    monkeypatch.setattr("tai42_skeleton.hooks.manager_reach._hooks_manager_reader", lambda: _Hooks())
    monkeypatch.setattr(instance, "on_serving_loop", lambda: False)
    row = await bed.enqueue_refused()
    assert (await apply_row(bed.svc, row)).outcome == "failed"
    assert emitted == ["states_outbox_save_failed"]


async def test_a_divergence_is_logged_counted_and_emitted_on_the_runs_trace(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[dict[str, Any]] = []

    class _Writer:
        def current_trace_id(self) -> str | None:
            return "trace-1"

        def current_span_id(self) -> str | None:
            return "span-1"

        def create_event(self, **kwargs: Any) -> None:
            events.append(kwargs)

    class _Monitoring:
        writer = _Writer()

    monkeypatch.setattr("tai42_skeleton.monitoring.get_monitoring", lambda: _Monitoring())
    monkeypatch.setattr("tai42_skeleton.monitoring.registry.get_monitoring", lambda: _Monitoring())
    before = outbox_metrics().divergences._value.get()
    row = await bed.enqueue(
        bed.write(bed.subject(), [{"op": "set", "path": ["n"], "value": 1, "guard": {"path": ["n"], "expected": None}}])
    )
    # Another writer sets n first (straight into the table: a facet write would apply this save first).
    await execute(
        "INSERT INTO state_records (state, target_kind, target_name, subject_kind, subject_key, data) "
        "VALUES (%s, 'agent', 'a', 'thread', 't1', '{\"n\": 5}'::jsonb)",
        (bed.state,),
    )
    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.states.outbox.apply"):
        assert (await apply_row(bed.svc, row)).outcome == "applied"
    assert f"pending save {row} diverged from its projection" in caplog.text
    assert outbox_metrics().divergences._value.get() == before + 1
    assert [e["name"] for e in events] == ["state:pending-save-divergence"]
    assert events[0]["trace_context"] == TraceContext(trace_id="trace-1", parent_span_id="span-1")
    assert events[0]["output"]["outbox_id"] == str(row)
