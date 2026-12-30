"""A pending save in its backoff on real Postgres: no attempt before it is due, and a reader or a scan waits for it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import monotonic
from typing import Any, Literal

import pytest
from psycopg import OperationalError
from tai42_contract.states.errors import StatePendingSaveFailedError, StatePendingSaveTimeoutError
from tai42_contract.states.models import WriteOrigin
from tai42_kit.clients.impl.postgres import pinned_connection
from tai42_kit.db import component_store_settings
from tai42_kit.time_testing import poll_until

from tai42_skeleton.states.db import STATES_COMPONENT
from tai42_skeleton.states.outbox import apply as apply_mod
from tai42_skeleton.states.outbox.apply import apply_row
from tai42_skeleton.states.outbox.keys import record_key
from tai42_skeleton.states.outbox.metrics import outbox_metrics
from tai42_skeleton.states.outbox.models import RowApply

from ..conftest import REAL_POSTGRES_FIXTURES
from .conftest import OutboxBed, execute, set_states_env

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]


def _set(value: int) -> list[dict[str, Any]]:
    return [{"op": "set", "path": ["n"], "value": value}]


class _FailingWrite:
    """The service's record write, failing with ``error`` the first ``times`` times; by default its connection is lost.

    A lost connection closes the pool every reader of the process shares.
    """

    def __init__(
        self,
        bed: OutboxBed,
        monkeypatch: pytest.MonkeyPatch,
        *,
        times: int,
        error: type[Exception] = OperationalError,
    ) -> None:
        self.attempts = 0
        self._times = times
        self._error = error
        self._write = bed.svc._commit_writes
        monkeypatch.setattr(bed.svc, "_commit_writes", self)

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.attempts += 1
        if self.attempts <= self._times:
            raise self._error("the write failed")
        return await self._write(*args, **kwargs)


async def _attempts(row: int) -> int:
    return (await execute("SELECT attempts FROM state_outbox WHERE id = %s", (row,)))[0][0]


async def test_an_apply_before_the_save_is_due_attempts_nothing_and_says_when_it_is(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_RETRY_BASE_SECONDS="10")
    row = await bed.enqueue(bed.write(bed.subject(), _set(1)))
    write = _FailingWrite(bed, monkeypatch, times=1)
    failed = await apply_row(bed.svc, row)
    early = await apply_row(bed.svc, row)
    assert (failed.outcome, early.outcome) == ("retry", "retry")
    assert failed.retry_in is not None
    assert early.retry_in is not None
    assert 0 < early.retry_in < failed.retry_in <= 10
    assert (write.attempts, await _attempts(row)) == (1, 1)
    await execute("UPDATE state_outbox SET next_attempt_at = clock_timestamp() WHERE id = %s", (row,))
    assert (await apply_row(bed.svc, row)).outcome == "applied"


async def test_readers_of_a_save_in_its_backoff_make_no_attempt_and_time_out_no_earlier_than_their_bound(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(
        monkeypatch,
        STATES_OUTBOX_RETRY_BASE_SECONDS="60",
        STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3",
        STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05",
    )
    row = await bed.enqueue(bed.write(bed.subject(), _set(1)))
    write = _FailingWrite(bed, monkeypatch, times=1)
    await apply_row(bed.svc, row)

    for _ in range(5):
        started = monotonic()
        with pytest.raises(StatePendingSaveTimeoutError, match=f"still has pending save {row} after 0.3s"):
            await bed.svc.read(bed.state, bed.subject())
        assert monotonic() - started >= 0.3
    assert (write.attempts, await _attempts(row)) == (1, 1)


async def test_a_reader_gets_the_record_of_a_save_that_recovers_inside_its_bound(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_RETRY_BASE_SECONDS="0.2")
    row = await bed.enqueue(bed.write(bed.subject(), _set(7)))
    write = _FailingWrite(bed, monkeypatch, times=2)
    record = await bed.svc.read(bed.state, bed.subject())
    assert record is not None
    assert record.data == {"n": 7}
    assert write.attempts == 3
    assert await bed.status(row) is None


async def test_a_newer_save_behind_one_in_its_backoff_spends_no_attempt_of_either(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_RETRY_BASE_SECONDS="60")
    older, newer = await bed.enqueue_together([bed.write(bed.subject(), _set(1))], [bed.write(bed.subject(), _set(2))])
    write = _FailingWrite(bed, monkeypatch, times=1)
    await apply_row(bed.svc, older)
    for _ in range(3):
        behind = await apply_row(bed.svc, newer)
        assert behind.outcome == "retry"
        assert behind.retry_in is not None
        assert 0 < behind.retry_in <= 60
    assert write.attempts == 1
    assert (await _attempts(older), await _attempts(newer)) == (1, 0)


async def _read_at_once(bed: OutboxBed, readers: int) -> list[Any]:
    """What each of ``readers`` concurrent reads of the bed's subject came to, a failure as its exception."""
    reads = (bed.svc.read(bed.state, bed.subject()) for _ in range(readers))
    return await asyncio.gather(*reads, return_exceptions=True)


async def test_five_readers_at_once_of_a_save_in_its_backoff_all_time_out_and_spend_no_attempt(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_RETRY_BASE_SECONDS="60", STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3")
    row = await bed.enqueue(bed.write(bed.subject(), _set(1)))
    write = _FailingWrite(bed, monkeypatch, times=1)
    await apply_row(bed.svc, row)
    read = await _read_at_once(bed, 5)
    assert [type(outcome) for outcome in read] == [StatePendingSaveTimeoutError] * 5
    assert (write.attempts, await _attempts(row)) == (1, 1)


@asynccontextmanager
async def _key_held(bed: OutboxBed) -> AsyncIterator[None]:
    """Hold the record key's lock of the bed's subject, on a session of its own."""
    async with pinned_connection(component_store_settings(STATES_COMPONENT)) as holder:
        await holder.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (record_key(bed.state, bed.subject()),)
        )
        yield


_WAITING_ON_THE_KEY = (
    "FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' AND wait_event = 'advisory'"
)


async def test_readers_whose_sessions_end_while_they_wait_on_a_save_in_its_backoff_spend_no_attempt(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_RETRY_BASE_SECONDS="60", STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="3")
    row = await bed.enqueue(bed.write(bed.subject(), _set(1)))
    write = _FailingWrite(bed, monkeypatch, times=1)
    await apply_row(bed.svc, row)
    counted = outbox_metrics().attempt_failures.labels("records", "transient")._value.get()

    async def _all_wait() -> bool:
        return (await execute(f"SELECT count(*) {_WAITING_ON_THE_KEY}"))[0][0] == 5

    async with _key_held(bed):
        reading = asyncio.create_task(_read_at_once(bed, 5))
        await poll_until(_all_wait)
        await execute(f"SELECT pg_terminate_backend(pid) {_WAITING_ON_THE_KEY}")
    read = await reading
    assert [type(outcome) for outcome in read] == [StatePendingSaveTimeoutError] * 5
    assert (write.attempts, await _attempts(row), await bed.status(row)) == (1, 1, "pending")
    assert outbox_metrics().attempt_failures.labels("records", "transient")._value.get() == counted
    assert f"pending save {row} met a failure before it is due, which counts as no attempt" in caplog.text


async def test_a_due_save_that_loses_its_connection_under_many_readers_records_one_attempt(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_RETRY_BASE_SECONDS="60", STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="1")
    row = await bed.enqueue(bed.write(bed.subject(), _set(1)))
    _FailingWrite(bed, monkeypatch, times=100)
    read = await _read_at_once(bed, 30)
    assert [outcome for outcome in read if not isinstance(outcome, Exception)] == []
    assert [outcome for outcome in read if isinstance(outcome, StatePendingSaveFailedError)] == []
    assert (await _attempts(row), await bed.status(row)) == (1, "pending")


async def _in_its_last_backoff(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, *, error: type[Exception] = OperationalError
) -> int:
    """A save every attempt of which fails with ``error``, waiting for its last one."""
    set_states_env(monkeypatch, STATES_OUTBOX_MAX_ATTEMPTS="2", STATES_OUTBOX_RETRY_BASE_SECONDS="0.4")
    row = await bed.enqueue(bed.write(bed.subject(), _set(1)))
    _FailingWrite(bed, monkeypatch, times=100, error=error)
    assert (await apply_row(bed.svc, row)).outcome == "retry"
    return row


def _another_runner_makes_the_last_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scan, back from its wait, meets the save only once another runner's last attempt has failed it."""
    real = apply_mod._apply_once
    met = 0

    async def _once(*args: Any) -> Any:
        nonlocal met
        met += 1
        if met == 2:
            last = await real(*args)
            assert isinstance(last, RowApply)
            assert last.outcome == "failed"
        return await real(*args)

    monkeypatch.setattr(apply_mod, "_apply_once", _once)


@pytest.mark.parametrize("door", ["a raising scan", "delete_declaration"])
async def test_a_save_another_runner_fails_while_a_scan_waits_refuses_the_scan(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    row = await _in_its_last_backoff(bed, monkeypatch)
    _another_runner_makes_the_last_attempt(monkeypatch)
    refused = (
        bed.svc.delete_declaration(bed.state)
        if door == "delete_declaration"
        else bed.svc.drain_pending_saves(bed.state, held="raise", scan=door)
    )
    with pytest.raises(StatePendingSaveFailedError, match=f"failed pending save {row}"):
        await refused
    assert await bed.svc.get_declaration(bed.state) is not None
    assert await bed.status(row) == "failed"


@pytest.mark.parametrize("held", ["skip", "count"])
async def test_a_save_another_runner_fails_while_a_scan_waits_is_named_by_the_scan(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, held: Literal["skip", "count"]
) -> None:
    row = await _in_its_last_backoff(bed, monkeypatch)
    _another_runner_makes_the_last_attempt(monkeypatch)
    saves = await bed.svc.drain_pending_saves(bed.state, held=held, scan="a scan")
    assert [(save.save_id, save.held_by) for save in saves] == [(str(row), str(row))]


async def test_a_prune_keeps_the_expired_record_of_a_save_another_runner_fails_while_it_waits(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    await bed.svc.replace(bed.state, bed.subject(), {"n": 5}, origin=WriteOrigin(consumer="c"))
    await execute("UPDATE state_declarations SET retention_days = 1 WHERE name = %s", (bed.state,))
    await execute("UPDATE state_records SET updated_at = now() - interval '9 days' WHERE state = %s", (bed.state,))
    row = await _in_its_last_backoff(bed, monkeypatch)
    _another_runner_makes_the_last_attempt(monkeypatch)
    pruned = await bed.svc.prune_expired()
    assert [save.save_id for save in pruned.held] == [str(row)]
    assert await execute("SELECT data FROM state_records WHERE state = %s", (bed.state,)) == [({"n": 5},)]


async def test_eight_scans_at_once_over_a_save_that_fails_all_name_it(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An error that closes no pool: the scans at work beside a failed attempt keep their connections.
    row = await _in_its_last_backoff(bed, monkeypatch, error=TimeoutError)
    scans = (bed.svc.drain_pending_saves(bed.state, held="skip", scan="a scan") for _ in range(8))
    named = await asyncio.gather(*scans)
    assert [[save.save_id for save in saves] for saves in named] == [[str(row)]] * 8


async def test_a_scan_whose_own_attempt_fails_after_another_runner_failed_the_save_names_it(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    row = await bed.enqueue(bed.write(bed.subject(), _set(1)))
    _FailingWrite(bed, monkeypatch, times=1)
    record = bed.svc._store.outbox_record_failure

    async def _after_another_runner(row_id: int, **kwargs: Any) -> Any:
        await bed.fail(row_id)
        return await record(row_id, **kwargs)

    monkeypatch.setattr(bed.svc._store, "outbox_record_failure", _after_another_runner)
    saves = await bed.svc.drain_pending_saves(bed.state, held="skip", scan="a scan")
    assert [save.save_id for save in saves] == [str(row)]
    assert "moved on before the failure was recorded" in caplog.text


async def test_a_save_that_failed_in_its_calls_holds_no_scan_of_the_records(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await bed.enqueue(bed.write(bed.subject(), _set(1)))

    async def _fails_in_its_calls() -> None:
        await execute(
            "UPDATE state_outbox SET status = 'failed', failed_phase = 'calls', failed_at = now(), "
            "records_applied_at = now() WHERE id = %s",
            (row,),
        )

    real = apply_mod._apply_once

    async def _once(*args: Any) -> Any:
        await _fails_in_its_calls()
        return await real(*args)

    monkeypatch.setattr(apply_mod, "_apply_once", _once)
    assert await bed.svc.drain_pending_saves(bed.state, held="raise", scan="a scan") == []
    assert (await apply_row(bed.svc, row)).outcome == "not_pending"
