"""A pending save in its backoff on real Postgres: nothing attempts it before it is due, and a reader waits for it."""

from __future__ import annotations

from time import monotonic
from typing import Any

import pytest
from psycopg import OperationalError
from tai42_contract.states.errors import StatePendingSaveTimeoutError

from tai42_skeleton.states.outbox.apply import apply_row

from ..conftest import REAL_POSTGRES_FIXTURES
from .conftest import OutboxBed, execute, set_states_env

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]


def _set(value: int) -> list[dict[str, Any]]:
    return [{"op": "set", "path": ["n"], "value": value}]


class _LostConnection:
    """The service's record write, losing its connection the first ``times`` times."""

    def __init__(self, bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, *, times: int) -> None:
        self.attempts = 0
        self._times = times
        self._write = bed.svc._commit_writes
        monkeypatch.setattr(bed.svc, "_commit_writes", self)

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.attempts += 1
        if self.attempts <= self._times:
            raise OperationalError("connection lost")
        return await self._write(*args, **kwargs)


async def _attempts(row: int) -> int:
    return (await execute("SELECT attempts FROM state_outbox WHERE id = %s", (row,)))[0][0]


async def test_an_apply_before_the_save_is_due_attempts_nothing_and_says_when_it_is(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_RETRY_BASE_SECONDS="10")
    row = await bed.enqueue(bed.write(bed.subject(), _set(1)))
    write = _LostConnection(bed, monkeypatch, times=1)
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
    write = _LostConnection(bed, monkeypatch, times=1)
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
    write = _LostConnection(bed, monkeypatch, times=2)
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
    write = _LostConnection(bed, monkeypatch, times=1)
    await apply_row(bed.svc, older)
    for _ in range(3):
        behind = await apply_row(bed.svc, newer)
        assert behind.outcome == "retry"
        assert behind.retry_in is not None
        assert 0 < behind.retry_in <= 60
    assert write.attempts == 1
    assert (await _attempts(older), await _attempts(newer)) == (1, 0)
