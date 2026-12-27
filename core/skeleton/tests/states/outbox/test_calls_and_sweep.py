"""Deferred calls on real Postgres: the claim, the lease, crash-resume, the sweep, and who runs them."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg import OperationalError
from tai42_contract.errors import CompletionOwedError
from tai42_contract.states.models import StateContext, SubjectCandidates
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until

from tai42_skeleton.app import epoch as epoch_mod
from tai42_skeleton.app import instance
from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.outbox import apply as apply_mod
from tai42_skeleton.states.outbox import enqueue as enqueue_mod
from tai42_skeleton.states.outbox import loud as loud_mod
from tai42_skeleton.states.outbox import sweep as sweep_mod
from tai42_skeleton.states.outbox.apply import in_flight_tasks, run_calls
from tai42_skeleton.states.outbox.drain import current_applying_save
from tai42_skeleton.states.outbox.metrics import outbox_metrics

from ..._refused_characters import refused_characters
from ..conftest import REAL_POSTGRES_FIXTURES, ProbeKind
from .conftest import OutboxBed, execute, set_states_env

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]


def _ctx(key: str = "A") -> StateContext:
    return StateContext(
        door="api:tools",
        candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={"thread": key}),
        thread=None,
    )


async def _calls_row(bed: OutboxBed, *calls: tuple[str, dict[str, Any]]) -> int:
    return await _calls_row_on("A", bed, *calls)


async def _calls_row_on(key: str, bed: OutboxBed, *calls: tuple[str, dict[str, Any]]) -> int:
    with state_context(_ctx(key)):
        return await bed.enqueue(calls=calls)


async def _failure(row: int) -> tuple[Any, ...]:
    return (await execute("SELECT status, failed_phase, last_error FROM state_outbox WHERE id = %s", (row,)))[0]


@pytest.fixture
async def sweeping(bed: OutboxBed, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[asyncio.Task[None]]:
    """The process's sweep, running a pass every 20 ms."""
    set_states_env(monkeypatch, STATES_OUTBOX_SWEEP_SECONDS="0.02")
    sweep_mod.start_state_outbox_sweep()
    task = sweep_mod._sweep_task
    assert task is not None
    yield task
    await sweep_mod.stop_state_outbox_sweep()


@pytest.fixture
def notified(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The failed-save notices sent."""
    sent: list[str] = []

    async def _notify(message: str, *, save_id: int, run_id: str | None) -> None:
        sent.append(message)

    monkeypatch.setattr(loud_mod, "notify_failed_save", _notify)
    return sent


async def test_the_probe_kind_receives_its_payload_and_a_stable_key_per_call(bed: OutboxBed, probe: ProbeKind) -> None:
    row = await _calls_row(bed, ("first", {"x": 1}), ("second", {"x": 2}))
    scopes: list[Any] = []
    real_apply = probe.apply

    async def _apply(payload: dict[str, Any], *, idempotency_key: str) -> None:
        scopes.append(current_applying_save())
        await real_apply(payload, idempotency_key=idempotency_key)

    probe.apply = _apply  # type: ignore[method-assign]
    await run_calls(bed.svc, row)
    assert probe.applied == [
        ({"target": "first", "arguments": {"x": 1}}, f"{row}:0"),
        ({"target": "second", "arguments": {"x": 2}}, f"{row}:1"),
    ]
    assert [s.save_id for s in scopes] == [row, row]
    assert current_applying_save() is None
    assert await bed.status(row) is None


async def test_a_claim_waits_for_an_older_outstanding_save_on_its_subjects(bed: OutboxBed, probe: ProbeKind) -> None:
    older = await bed.enqueue(bed.write(bed.subject("A"), [{"op": "set", "path": ["n"], "value": 1}]))
    row = await _calls_row(bed, ("echo", {}))
    await run_calls(bed.svc, row)
    assert probe.applied == []
    assert await bed.status(row) == "calls"
    assert await bed.status(older) == "pending"


async def test_a_failing_call_backs_off_then_fails_the_row_in_its_calls_phase(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_contract.states.errors import DeferredCallRefusedError

    from tai42_skeleton.states.outbox import loud as loud_mod

    async def _notify(message: str, *, save_id: int, run_id: str | None) -> None:
        return None

    monkeypatch.setattr(loud_mod, "notify_failed_save", _notify)
    probe.raises = DeferredCallRefusedError("refused")
    row = await _calls_row(bed, ("echo", {}))
    await run_calls(bed.svc, row)
    status, phase, error, done = (
        await execute("SELECT status, failed_phase, last_error, calls_done FROM state_outbox WHERE id = %s", (row,))
    )[0]
    assert (status, phase, done) == ("failed", "calls", 0)
    assert error == "DeferredCallRefusedError: refused"


async def test_a_call_that_landed_with_its_completion_owed_fails_the_row_at_its_first_attempt(
    bed: OutboxBed, probe: ProbeKind, notified: list[str]
) -> None:
    probe.raises = CompletionOwedError("record r landed", "its reader is not yet told", ValueError("store down"))
    row = await _calls_row(bed, ("echo", {}))
    await run_calls(bed.svc, row)
    assert await execute("SELECT attempts FROM state_outbox WHERE id = %s", (row,)) == [(1,)]
    assert await _failure(row) == (
        "failed",
        "calls",
        "CompletionOwedError: record r landed; its reader is not yet told: store down",
    )
    assert len(notified) == 1


@refused_characters
async def test_a_call_whose_error_text_the_column_refuses_backs_off_and_runs_no_more_than_its_attempts(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch, text: str, held: str
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_MAX_ATTEMPTS="2")
    probe.raises = TimeoutError(text)
    row = await _calls_row(bed, ("echo", {}))
    for attempts, status in ((1, "calls"), (2, "failed")):
        await run_calls(bed.svc, row)
        # Before its backoff ends the call is not due and nothing runs.
        await run_calls(bed.svc, row)
        assert len(probe.applied) == attempts
        assert await execute("SELECT attempts, status, last_error FROM state_outbox WHERE id = %s", (row,)) == [
            (attempts, status, f"TimeoutError: {held}")
        ]
        await execute("UPDATE state_outbox SET next_attempt_at = now() WHERE id = %s AND status = 'calls'", (row,))


@pytest.mark.parametrize("resumable", [True, False])
async def test_a_call_a_lapsed_claim_interrupted_is_re_run_only_when_resumable(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch, resumable: bool
) -> None:
    from tai42_skeleton.states.outbox import loud as loud_mod

    async def _notify(message: str, *, save_id: int, run_id: str | None) -> None:
        return None

    monkeypatch.setattr(loud_mod, "notify_failed_save", _notify)
    probe.resume = resumable
    row = await _calls_row(bed, ("echo", {}))
    await execute(
        "UPDATE state_outbox SET status = 'running', claimed_by = 'dead', lease_until = now() - interval '1 second' "
        "WHERE id = %s",
        (row,),
    )
    await run_calls(bed.svc, row)
    if resumable:
        assert probe.applied == [({"target": "echo", "arguments": {}}, f"{row}:0")]
        assert await bed.status(row) is None
    else:
        assert probe.applied == []
        status, error = (await execute("SELECT status, last_error FROM state_outbox WHERE id = %s", (row,)))[0]
        assert status == "failed"
        assert (
            error == "deferred call 'echo' was interrupted before its end was recorded, "
            "and its tool does not declare crash-resume"
        )


async def _cut_in_its_call(bed: OutboxBed, probe: ProbeKind, row: int) -> None:
    """Run the save's calls, end the run while its call is in progress, and let its lease lapse."""
    probe.gate = asyncio.Event()
    seen = len(probe.applied)
    runner = asyncio.create_task(run_calls(bed.svc, row))
    await poll_until(lambda: len(probe.applied) > seen)
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await runner
    probe.gate = None
    assert await bed.status(row) == "running"
    await execute("UPDATE state_outbox SET lease_until = now() - interval '1 second' WHERE id = %s", (row,))


async def _attempts_and_failure(row: int) -> tuple[Any, ...]:
    rows = await execute("SELECT status, attempts, failed_phase, last_error FROM state_outbox WHERE id = %s", (row,))
    return rows[0]


_NO_ATTEMPTS_REMAIN = (
    "deferred call 'echo' was interrupted on attempt 2 of 2 before its end was recorded, and no attempts remain"
)


async def test_a_resumable_call_cut_on_its_last_attempt_fails_its_save_loudly_and_a_retry_runs_it_again(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch, notified: list[str]
) -> None:
    events: list[tuple[str, Any, Any, Any]] = []

    async def _emit(topic: str, payload: dict[str, Any], *, failure_desc: str) -> None:
        events.append((topic, payload["phase"], payload["error_kind"], payload["error"]))

    monkeypatch.setattr(loud_mod, "emit_platform_event", _emit)
    set_states_env(monkeypatch, STATES_OUTBOX_MAX_ATTEMPTS="2")
    probe.resume = True
    failed = outbox_metrics().failed.labels("calls")
    before = failed._value.get()
    row = await _calls_row(bed, ("echo", {}))
    await _cut_in_its_call(bed, probe, row)
    await _cut_in_its_call(bed, probe, row)
    await run_calls(bed.svc, row)
    assert len(probe.applied) == 2
    assert await _attempts_and_failure(row) == ("failed", 2, "calls", _NO_ATTEMPTS_REMAIN)
    assert [_NO_ATTEMPTS_REMAIN in notice for notice in notified] == [True]
    assert events == [("states_outbox_save_failed", "calls", None, _NO_ATTEMPTS_REMAIN)]
    assert failed._value.get() == before + 1

    assert (await bed.svc.retry_pending_save(row)).requeued is True
    await run_calls(bed.svc, row)
    assert probe.applied == [({"target": "echo", "arguments": {}}, f"{row}:0")] * 3
    assert await bed.status(row) is None


async def test_a_transient_failure_and_a_cut_count_as_attempts_together(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch, notified: list[str]
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_MAX_ATTEMPTS="2")
    probe.resume = True
    probe.raises = TimeoutError("slow")
    row = await _calls_row(bed, ("echo", {}))
    await run_calls(bed.svc, row)
    assert await _attempts_and_failure(row) == ("calls", 1, None, "TimeoutError: slow")
    await execute("UPDATE state_outbox SET next_attempt_at = now() WHERE id = %s", (row,))
    probe.raises = None
    await _cut_in_its_call(bed, probe, row)
    await run_calls(bed.svc, row)
    assert len(probe.applied) == 2
    assert await _attempts_and_failure(row) == ("failed", 2, "calls", _NO_ATTEMPTS_REMAIN)
    assert len(notified) == 1


async def test_a_cut_call_that_is_not_resumable_reads_the_one_attempt_it_ran(
    bed: OutboxBed, probe: ProbeKind, notified: list[str]
) -> None:
    row = await _calls_row(bed, ("echo", {}))
    await _cut_in_its_call(bed, probe, row)
    await run_calls(bed.svc, row)
    assert len(probe.applied) == 1
    assert await _attempts_and_failure(row) == (
        "failed",
        1,
        "calls",
        "deferred call 'echo' was interrupted before its end was recorded, and its tool does not declare crash-resume",
    )


async def test_a_run_cut_after_its_last_call_was_recorded_finishes_its_save_with_no_attempt_left(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch, notified: list[str]
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_MAX_ATTEMPTS="2")
    probe.resume = True
    row = await _calls_row(bed, ("echo", {}))
    await execute(
        "UPDATE state_outbox SET status = 'running', claimed_by = 'dead', attempts = 2, calls_done = 1, "
        "lease_until = now() - interval '1 second' WHERE id = %s",
        (row,),
    )
    await run_calls(bed.svc, row)
    assert await bed.status(row) is None
    assert (probe.applied, notified) == ([], [])


async def test_a_call_whose_end_could_not_be_recorded_stays_claimed_and_is_not_run_again(
    bed: OutboxBed,
    probe: ProbeKind,
    monkeypatch: pytest.MonkeyPatch,
    notified: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    row = await _calls_row(bed, ("echo", {}))

    async def _lost(*args: Any) -> bool:
        raise OperationalError("connection lost")

    with monkeypatch.context() as faulty, caplog.at_level(logging.ERROR, logger=apply_mod.__name__):
        faulty.setattr(bed.svc._store, "outbox_call_done", _lost)
        await run_calls(bed.svc, row)
    assert f"pending save {row} could not be recorded" in caplog.text
    assert await _attempts_and_failure(row) == ("running", 1, None, None)
    # The claim still stands, so nothing runs the call; once it lapses the call is one that was interrupted.
    await run_calls(bed.svc, row)
    assert await bed.status(row) == "running"
    await execute("UPDATE state_outbox SET lease_until = now() - interval '1 second' WHERE id = %s", (row,))
    await run_calls(bed.svc, row)
    assert len(probe.applied) == 1
    assert await _attempts_and_failure(row) == (
        "failed",
        1,
        "calls",
        "deferred call 'echo' was interrupted before its end was recorded, and its tool does not declare crash-resume",
    )
    assert len(notified) == 1


async def test_a_save_whose_removal_failed_after_its_last_call_is_removed_once_the_claim_lapses(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch, notified: list[str]
) -> None:
    row = await _calls_row(bed, ("echo", {}))

    async def _lost(*args: Any) -> bool:
        raise OperationalError("connection lost")

    with monkeypatch.context() as faulty:
        faulty.setattr(bed.svc._store, "outbox_delete_claimed", _lost)
        await run_calls(bed.svc, row)
    assert await bed.status(row) == "running"
    await execute("UPDATE state_outbox SET lease_until = now() - interval '1 second' WHERE id = %s", (row,))
    await run_calls(bed.svc, row)
    assert await bed.status(row) is None
    assert (len(probe.applied), notified) == (1, [])


async def _a_row_past_its_first_call(bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch) -> int:
    """Two resumable calls under a limit of 2: ``first`` timed out once; its second run is due and will succeed."""
    set_states_env(monkeypatch, STATES_OUTBOX_MAX_ATTEMPTS="2")
    probe.resume = True
    probe.raises = TimeoutError("slow")
    row = await _calls_row(bed, ("first", {}), ("second", {}))
    await run_calls(bed.svc, row)
    assert await _attempts_and_failure(row) == ("calls", 1, None, "TimeoutError: slow")
    await execute("UPDATE state_outbox SET next_attempt_at = now() WHERE id = %s", (row,))
    probe.raises = None
    probe.applied.clear()
    return row


def _ran(probe: ProbeKind) -> list[str]:
    return [payload["target"] for payload, _key in probe.applied]


async def _cut_in_the_second_call(bed: OutboxBed, probe: ProbeKind, row: int) -> None:
    """Run the save's calls, ``first`` to its end where it is not done, and cut the run inside ``second``."""
    real = probe.apply
    hanging = asyncio.Event()

    async def _hang_in_second(payload: dict[str, Any], *, idempotency_key: str) -> None:
        await real(payload, idempotency_key=idempotency_key)
        if payload["target"] == "second":
            hanging.set()
            await asyncio.Event().wait()

    probe.apply = _hang_in_second  # type: ignore[method-assign]
    runner = asyncio.create_task(run_calls(bed.svc, row))
    await poll_until(lambda: hanging.is_set() or runner.done())
    assert hanging.is_set(), "the second call never ran"
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await runner
    probe.apply = real  # type: ignore[method-assign]
    await execute("UPDATE state_outbox SET lease_until = now() - interval '1 second' WHERE id = %s", (row,))


async def test_a_call_cut_once_runs_again_whatever_attempts_the_call_before_it_spent(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch, notified: list[str]
) -> None:
    row = await _a_row_past_its_first_call(bed, probe, monkeypatch)
    await _cut_in_the_second_call(bed, probe, row)
    await run_calls(bed.svc, row)
    assert _ran(probe) == ["first", "second", "second"]
    assert await bed.status(row) is None
    assert notified == []


async def test_a_second_call_cut_on_its_own_last_attempt_fails_the_save(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch, notified: list[str]
) -> None:
    row = await _a_row_past_its_first_call(bed, probe, monkeypatch)
    await _cut_in_the_second_call(bed, probe, row)
    await _cut_in_the_second_call(bed, probe, row)
    await run_calls(bed.svc, row)
    assert _ran(probe) == ["first", "second", "second"]
    assert await _attempts_and_failure(row) == (
        "failed",
        2,
        "calls",
        "deferred call 'second' was interrupted on attempt 2 of 2 before its end was recorded, and no attempts remain",
    )
    assert len(notified) == 1


async def test_a_second_call_on_its_first_attempt_reads_no_error_of_the_call_before_it(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await _a_row_past_its_first_call(bed, probe, monkeypatch)
    real = probe.apply
    seen: dict[str, tuple[Any, ...]] = {}

    async def _read_the_row(payload: dict[str, Any], *, idempotency_key: str) -> None:
        await real(payload, idempotency_key=idempotency_key)
        seen[payload["target"]] = await _attempts_and_failure(row)

    monkeypatch.setattr(probe, "apply", _read_the_row)
    await run_calls(bed.svc, row)
    assert seen == {"first": ("running", 2, None, "TimeoutError: slow"), "second": ("running", 1, None, None)}


async def test_a_second_call_that_times_out_once_backs_off_on_its_own_first_attempt(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await _a_row_past_its_first_call(bed, probe, monkeypatch)
    real = probe.apply

    async def _second_times_out(payload: dict[str, Any], *, idempotency_key: str) -> None:
        await real(payload, idempotency_key=idempotency_key)
        if payload["target"] == "second":
            raise TimeoutError("slow")

    monkeypatch.setattr(probe, "apply", _second_times_out)
    await run_calls(bed.svc, row)
    assert _ran(probe) == ["first", "second"]
    assert await _attempts_and_failure(row) == ("calls", 1, None, "TimeoutError: slow")


async def test_the_heartbeat_extends_the_lease_while_the_call_runs(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_CLAIM_LEASE_SECONDS="0.6")
    probe.gate = asyncio.Event()
    row = await _calls_row(bed, ("echo", {}))
    runner = asyncio.create_task(run_calls(bed.svc, row))
    await poll_until(lambda: bool(probe.applied))

    async def lease_until() -> Any:
        return (await execute("SELECT lease_until FROM state_outbox WHERE id = %s", (row,)))[0][0]

    first = await lease_until()

    async def extended() -> bool:
        return await lease_until() > first

    # The call is held at its gate: only the heartbeat moves the lease.
    await poll_until(extended)
    probe.gate.set()
    await runner
    assert await bed.status(row) is None


async def test_one_failed_heartbeat_is_logged_and_the_next_one_keeps_the_claim(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_CLAIM_LEASE_SECONDS="0.6")
    probe.gate = asyncio.Event()
    row = await _calls_row(bed, ("echo", {}))
    heartbeat = bed.svc._store.outbox_heartbeat
    beats: list[bool | None] = []

    async def _first_beat_lost(*args: Any) -> bool:
        if not beats:
            beats.append(None)
            raise OperationalError("connection lost")
        beats.append(await heartbeat(*args))
        return True

    monkeypatch.setattr(bed.svc._store, "outbox_heartbeat", _first_beat_lost)
    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.states.outbox.apply"):
        runner = asyncio.create_task(run_calls(bed.svc, row))
        # Four beats span more than the lease the claim was taken with.
        await poll_until(lambda: len(beats) >= 4)
    assert beats[1:] == [True] * (len(beats) - 1)
    (warned,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert f"pending save {row}" in warned.getMessage()
    assert warned.exc_info is not None
    assert row not in await bed.svc._store.outbox_due_calls(100)
    await run_calls(bed.svc, row)
    assert len(probe.applied) == 1
    probe.gate.set()
    await runner
    assert await bed.status(row) is None


_OWN_CANCEL = (
    "DeferredCallCancelledError: deferred call 'second' raised its own CancelledError; nothing cancelled this save"
)


async def _row_whose_second_call_raises_its_own_cancel(bed: OutboxBed, probe: ProbeKind) -> int:
    """A calls row whose first call is done and whose second raises ``CancelledError`` itself."""
    probe.raises = asyncio.CancelledError("its own")
    row = await _calls_row(bed, ("first", {}), ("second", {}))
    await execute("UPDATE state_outbox SET calls_done = 1 WHERE id = %s", (row,))
    return row


async def test_a_call_raising_its_own_cancel_on_the_fast_path_fails_the_save(
    bed: OutboxBed, probe: ProbeKind, notified: list[str]
) -> None:
    row = await _row_whose_second_call_raises_its_own_cancel(bed, probe)
    fast = asyncio.create_task(apply_mod.apply_and_call(bed.svc, row, has_calls=True))
    await poll_until(fast.done)
    assert not fast.cancelled()
    assert await _failure(row) == ("failed", "calls", _OWN_CANCEL)
    assert len(notified) == 1


async def test_a_call_raising_its_own_cancel_in_the_sweep_fails_the_save_and_the_sweep_goes_on(
    bed: OutboxBed, probe: ProbeKind, notified: list[str], sweeping: asyncio.Task[None]
) -> None:
    row = await _row_whose_second_call_raises_its_own_cancel(bed, probe)
    await poll_until(lambda: bool(notified) or sweeping.done())
    assert not sweeping.done()
    assert await _failure(row) == ("failed", "calls", _OWN_CANCEL)
    probe.raises = None
    later = await _calls_row_on("B", bed, ("third", {}))

    async def gone() -> bool:
        return await bed.status(later) is None

    await poll_until(gone)
    assert not sweeping.done()


async def test_a_run_that_is_itself_cancelled_records_no_failure(bed: OutboxBed, probe: ProbeKind) -> None:
    probe.gate = asyncio.Event()
    row = await _calls_row(bed, ("echo", {}))
    runner = asyncio.create_task(run_calls(bed.svc, row))
    await poll_until(lambda: bool(probe.applied))
    runner.cancel()
    await poll_until(runner.done)
    assert runner.cancelled()
    assert await bed.status(row) == "running"


async def test_a_lapsed_claim_whose_resumable_check_raises_fails_its_save_alone(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch, notified: list[str]
) -> None:
    async def _raises(payload: dict[str, Any]) -> bool:
        raise RuntimeError("the check broke")

    monkeypatch.setattr(probe, "resumable", _raises)
    lapsed = await _calls_row(bed, ("echo", {}))
    await execute(
        "UPDATE state_outbox SET status = 'running', claimed_by = 'dead', lease_until = now() - interval '1 second' "
        "WHERE id = %s",
        (lapsed,),
    )
    later = await _calls_row_on("B", bed, ("later", {}))
    await sweep_mod.sweep_pass()
    await asyncio.gather(*in_flight_tasks())
    assert await _failure(lapsed) == ("failed", "calls", "RuntimeError: the check broke")
    assert probe.applied == [({"target": "later", "arguments": {}}, f"{later}:0")]
    assert await bed.status(later) is None
    assert len(notified) == 1


async def test_a_claim_taken_over_cancels_the_running_call(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_CLAIM_LEASE_SECONDS="0.3")
    probe.gate = asyncio.Event()
    row = await _calls_row(bed, ("echo", {}))
    runner = asyncio.create_task(run_calls(bed.svc, row))
    await poll_until(lambda: bool(probe.applied))
    await execute("UPDATE state_outbox SET claimed_by = 'other' WHERE id = %s", (row,))
    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.states.outbox.apply"):
        await asyncio.wait_for(runner, WAIT_TIMEOUT_S)
    assert f"pending save {row} lost its calls claim" in caplog.text
    assert (await execute("SELECT status, claimed_by FROM state_outbox WHERE id = %s", (row,)))[0] == (
        "running",
        "other",
    )


async def test_the_sweep_recovers_a_pending_save_and_a_lapsed_claim(bed: OutboxBed, probe: ProbeKind) -> None:
    pending = await bed.enqueue(bed.write(bed.subject("P"), [{"op": "set", "path": ["n"], "value": 1}]))
    probe.resume = True
    lapsed = await _calls_row(bed, ("echo", {}))
    await execute(
        "UPDATE state_outbox SET status = 'running', claimed_by = 'dead', lease_until = now() - interval '1 second' "
        "WHERE id = %s",
        (lapsed,),
    )
    await sweep_mod.sweep_pass()
    await asyncio.gather(*in_flight_tasks())
    assert await bed.status(pending) is None
    assert await bed.status(lapsed) is None
    assert probe.applied == [({"target": "echo", "arguments": {}}, f"{lapsed}:0")]


async def test_a_config_reload_leaves_the_swept_call_in_progress_to_finish(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_SWEEP_SECONDS="0.02")
    retires: list[Callable[[], Awaitable[None]]] = []
    monkeypatch.setattr(
        epoch_mod, "current_epoch_or_none", lambda: SimpleNamespace(register_periodic_loop=retires.append)
    )
    probe.gate = asyncio.Event()
    row = await _calls_row(bed, ("echo", {}))
    sweep_mod.start_state_outbox_sweep()
    try:
        await poll_until(lambda: bool(probe.applied))
        # The next generation's start, then the retire of the one before it.
        sweep_mod.start_state_outbox_sweep()
        await retires[0]()
        assert await bed.status(row) == "running"
        probe.gate.set()

        async def gone() -> bool:
            return await bed.status(row) != "running"

        await poll_until(gone)
        assert await bed.status(row) is None
        assert len(probe.applied) == 1
    finally:
        await sweep_mod.stop_state_outbox_sweep()


async def test_at_shutdown_the_call_in_progress_finishes_and_no_further_row_is_claimed(
    bed: OutboxBed, probe: ProbeKind
) -> None:
    probe.gate = asyncio.Event()
    first = await _calls_row(bed, ("first", {}))
    second = await _calls_row_on("B", bed, ("second", {}))
    await sweep_mod.sweep_pass()
    await poll_until(lambda: bool(probe.applied))
    stop = asyncio.create_task(sweep_mod.stop_state_outbox_sweep())
    await asyncio.sleep(0)
    probe.gate.set()
    await stop
    assert await bed.status(first) is None
    assert await bed.status(second) == "calls"
    assert [payload["target"] for payload, _key in probe.applied] == ["first"]


async def test_off_the_serving_loop_the_records_apply_inline_and_the_calls_wait_for_the_sweep(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(enqueue_mod, "dispatch_pending_save", _REAL_DISPATCH)
    monkeypatch.setattr(instance, "on_serving_loop", lambda: False)
    with state_context(_ctx()):
        row = await bed.enqueue(
            bed.write(bed.subject("A"), [{"op": "set", "path": ["n"], "value": 1}]), calls=(("echo", {}),)
        )
    assert await bed.status(row) == "calls"
    assert probe.applied == []
    record = await bed.svc.read(bed.state, bed.subject("A"))
    assert record is not None
    assert record.data == {"n": 1}
    await sweep_mod.sweep_pass()
    await asyncio.gather(*in_flight_tasks())
    assert probe.applied == [({"target": "echo", "arguments": {}}, f"{row}:0")]
    assert await bed.status(row) is None


async def test_on_the_serving_loop_a_readers_help_along_never_waits_for_the_calls(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(enqueue_mod, "dispatch_pending_save", _REAL_DISPATCH)
    monkeypatch.setattr(instance, "on_serving_loop", lambda: True)
    probe.gate = asyncio.Event()
    real_apply_row = apply_mod.apply_row
    applied_by: list[str] = []

    async def _slow_fast_path(service: Any, row_id: int, *, deadline: float | None = None) -> Any:
        if deadline is None:  # the fast path's root task: the reader's help-along wins the record part
            await poll_until(lambda: bool(applied_by))
        outcome = await real_apply_row(service, row_id, deadline=deadline)
        applied_by.append(f"{'reader' if deadline is not None else 'fast'}:{outcome.outcome}")
        return outcome

    monkeypatch.setattr(apply_mod, "apply_row", _slow_fast_path)
    with state_context(_ctx()):
        row = await bed.enqueue(
            bed.write(bed.subject("A"), [{"op": "set", "path": ["n"], "value": 1}]), calls=(("echo", {}),)
        )
    from tai42_skeleton.states.outbox import drain as drain_mod

    monkeypatch.setattr(drain_mod, "apply_row", _slow_fast_path)
    record = await bed.svc.read(bed.state, bed.subject("A"))
    assert record is not None
    assert record.data == {"n": 1}
    assert applied_by[0] == "reader:applied"
    assert probe.applied == []  # the call has not run on the reader's wait
    await poll_until(lambda: bool(probe.applied))
    assert probe.applied == [({"target": "echo", "arguments": {}}, f"{row}:0")]
    probe.gate.set()
    await asyncio.gather(*in_flight_tasks())
    assert await bed.status(row) is None


async def test_the_retry_door_re_runs_the_calls_through_the_fast_path(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(instance, "on_serving_loop", lambda: True)
    row = await _calls_row(bed, ("echo", {}))
    await execute(
        "UPDATE state_outbox SET status = 'failed', failed_phase = 'calls', failed_at = now(), "
        "last_error = 'X: boom' WHERE id = %s",
        (row,),
    )
    outcome = await bed.svc.retry_pending_save(row)
    assert outcome.requeued is True
    assert outcome.row is not None
    assert outcome.row.status == "calls"
    await asyncio.gather(*in_flight_tasks())
    assert probe.applied == [({"target": "echo", "arguments": {}}, f"{row}:0")]
    assert await bed.status(row) is None


_REAL_DISPATCH = enqueue_mod.dispatch_pending_save
