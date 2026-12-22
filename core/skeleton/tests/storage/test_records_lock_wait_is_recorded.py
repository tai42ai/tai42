"""A wait for the stored files' records lock is a recorded wait, on whichever store stands.

A configuration's write may hold the records across the process's own reload, so whatever waits
for the records lock waits on a party that may drive a retire of its generation. While it waits
its admitted work leaves the in-flight count, its tool run is recorded as waiting (the retire
neither drains nor cancels it) and its fork-gate job span is parked (a re-import never waits for
it); once the lock is taken it is ordinary work again. Every exit of the acquisition ends the wait,
and an error of the acquisition or of the wait's bookkeeping propagates with nothing held.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import pytest
from tai42_contract.tools import TemplateRef
from tai42_kit.fork_gate import fork_gate
from tai42_kit.time_testing import STAYS_CLEAR_S, WAIT_TIMEOUT_S, park_until, poll_until

from tai42_skeleton.app import reload_gate as reload_gate_mod
from tai42_skeleton.app.epoch import Epoch, current_epoch
from tai42_skeleton.storage.everyone_shared import hold_files_shared_with_everyone
from tai42_skeleton.storage.ownership import StoredFileOwnership, stored_file_ownership

from .._fakes.fork_gate_exclusive import ExclusiveForkGateHolder
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import HeldMemoryRecords, MemoryStoredFileOwnership, install_stored_file_ownership
from ..app._admitted_request import served_request
from ..app._boot_generation import ClosingSupervisor, epoch_state_reset, install_boot
from ..app._deferred_retire_tail import deferred_tails_finished
from ..app._supervised_retire import RETIRE_REASON, bus_delivered_reload, supervised

pytestmark = pytest.mark.usefixtures(epoch_state_reset.__name__)

FILE = "x/everyone"
# The bound the product gives a job span's wait, shortened so the span counts past it in the test.
_JOB_SPAN_WAIT_S = 0.2


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    store = install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())
    store.own(FILE, "x", visibility="shared", shared_with="*")
    return store


class _HeldElsewhere:
    """``FILE``'s record held on the store itself by another party, from :meth:`take` until :meth:`let_go`."""

    def __init__(self, store: MemoryStoredFileOwnership) -> None:
        self._store = store
        self._let_go = asyncio.Event()
        self._holder: asyncio.Task[None] | None = None

    async def _hold(self) -> None:
        async with self._store.held([FILE]):
            await park_until(self._let_go)

    async def take(self) -> None:
        self._holder = asyncio.create_task(self._hold())
        await poll_until(lambda: self._store._locks[FILE].locked())

    async def let_go(self) -> None:
        assert self._holder is not None
        self._let_go.set()
        await asyncio.wait_for(self._holder, WAIT_TIMEOUT_S)


def _served_hold(
    epoch: Epoch, hold: Callable[[], AbstractAsyncContextManager[object]]
) -> tuple[asyncio.Task[None], asyncio.Event, asyncio.Event]:
    """Serve one request admitted on ``epoch`` that enters ``hold``; answers it, its entered event, its release."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _body() -> None:
        async with hold():
            entered.set()
            await park_until(release)

    return served_request(epoch, _body), entered, release


async def test_a_supervised_run_waiting_on_a_held_record_is_left_out_of_the_retire_and_answers_its_own_verdict(
    records: MemoryStoredFileOwnership,
) -> None:
    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    elsewhere = _HeldElsewhere(records)
    await elsewhere.take()

    async def _unshare() -> None:
        try:
            async with stored_file_ownership().held([FILE]) as held:
                log.append(f"held {sorted(held.records)}")
        except asyncio.CancelledError as exc:
            log.append(f"cancelled: {exc}")
            raise

    run = supervised(_unshare)
    await poll_until(lambda: records.waiting[FILE] == 1)
    await bus_delivered_reload(drain_deadline=0.05)
    assert run.cancelling() == 0, "the retire cancelled a run waiting on the records lock"
    assert log == [], "the retire drained or closed under a run waiting on the records lock"
    await elsewhere.let_go()
    await asyncio.wait_for(asyncio.gather(run, return_exceptions=True), WAIT_TIMEOUT_S)
    await deferred_tails_finished()
    assert log == [f"held ['{FILE}']", "closed"]
    assert f"cancelled: {RETIRE_REASON}" not in log


async def test_a_job_waiting_on_a_held_record_parks_its_span_and_counts_again_before_it_holds(
    records: MemoryStoredFileOwnership,
) -> None:
    elsewhere = _HeldElsewhere(records)
    await elsewhere.take()
    inside: list[int] = []

    async def _job() -> None:
        async with fork_gate.job_span_async(timeout=WAIT_TIMEOUT_S), stored_file_ownership().held([FILE]):
            inside.append(fork_gate.live_spans)

    task = asyncio.create_task(_job())
    await poll_until(lambda: records.waiting[FILE] == 1)
    assert fork_gate.live_spans == 0, "a job waiting on the records lock holds a re-import up"
    await elsewhere.let_go()
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert inside == [1]


async def test_a_request_waiting_on_a_held_record_leaves_the_in_flight_count_until_it_holds(
    records: MemoryStoredFileOwnership,
) -> None:
    install_boot("boot-app")
    boot = current_epoch()
    elsewhere = _HeldElsewhere(records)
    await elsewhere.take()
    request, entered, release = _served_hold(boot, lambda: stored_file_ownership().held([FILE]))
    await poll_until(lambda: bool(boot.waiting))
    assert boot.in_flight == 0, "a request waiting on the records lock is counted in flight"
    await elsewhere.let_go()
    await asyncio.wait_for(entered.wait(), WAIT_TIMEOUT_S)
    assert boot.in_flight == 1
    assert not boot.waiting
    release.set()
    await asyncio.wait_for(request, WAIT_TIMEOUT_S)


async def test_a_configuration_hold_waiting_behind_another_hold_is_recorded_the_same(
    monkeypatch: pytest.MonkeyPatch, records: MemoryStoredFileOwnership
) -> None:
    set_ownership_gate(monkeypatch, enable=True)
    install_boot("boot-app")
    boot = current_epoch()
    elsewhere = _HeldElsewhere(records)
    await elsewhere.take()
    named = [("setting S", [TemplateRef(id=FILE, site="value")])]
    request, entered, release = _served_hold(boot, lambda: hold_files_shared_with_everyone(named, ValueError))
    await poll_until(lambda: bool(boot.waiting))
    assert boot.in_flight == 0
    await elsewhere.let_go()
    await asyncio.wait_for(entered.wait(), WAIT_TIMEOUT_S)
    assert boot.in_flight == 1
    assert not boot.waiting
    release.set()
    await asyncio.wait_for(request, WAIT_TIMEOUT_S)


async def test_a_claim_waiting_on_a_held_record_is_recorded_the_same(records: MemoryStoredFileOwnership) -> None:
    install_boot("boot-app")
    boot = current_epoch()
    elsewhere = _HeldElsewhere(records)
    await elsewhere.take()
    claim = StoredFileOwnership(owner="y")
    request, entered, release = _served_hold(boot, lambda: stored_file_ownership().claim_or_hold(FILE, claim))
    await poll_until(lambda: bool(boot.waiting))
    assert boot.in_flight == 0
    await elsewhere.let_go()
    await asyncio.wait_for(entered.wait(), WAIT_TIMEOUT_S)
    assert boot.in_flight == 1
    assert not boot.waiting
    release.set()
    await asyncio.wait_for(request, WAIT_TIMEOUT_S)


async def test_a_supervised_run_holding_the_record_is_ordinary_work_again(records: MemoryStoredFileOwnership) -> None:
    install_boot("boot-app")
    boot = current_epoch()
    waiting_inside: list[bool] = []

    async def _edit() -> None:
        async with stored_file_ownership().held([FILE]):
            waiting_inside.append(bool(boot.waiting_tasks))

    await asyncio.wait_for(supervised(_edit), WAIT_TIMEOUT_S)
    assert waiting_inside == [False]
    assert not boot.waiting_tasks


class _EntryFails(MemoryStoredFileOwnership):
    """A store whose lock-taking entries raise on entry, holding nothing."""

    def held(self, resource_ids: Collection[str]) -> AbstractAsyncContextManager[HeldMemoryRecords]:
        return self._failing()

    def claim_or_hold(
        self, resource_id: str, ownership: StoredFileOwnership
    ) -> AbstractAsyncContextManager[HeldMemoryRecords]:
        return self._failing()

    @asynccontextmanager
    async def _failing(self) -> AsyncIterator[HeldMemoryRecords]:
        raise RuntimeError("records unreachable")
        yield HeldMemoryRecords({})  # pragma: no cover - the entry raises first


async def test_an_entry_that_raises_ends_the_wait_and_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    install_stored_file_ownership(monkeypatch, _EntryFails())
    install_boot("boot-app")
    boot = current_epoch()
    ran: list[bool] = []

    async def _body() -> None:
        with pytest.raises(RuntimeError, match=r"^records unreachable$"):
            async with stored_file_ownership().held([FILE]):
                ran.append(True)
        assert boot.in_flight == 1
        assert not boot.waiting

    await asyncio.wait_for(served_request(boot, _body), WAIT_TIMEOUT_S)
    assert ran == []


async def test_a_waiter_cancelled_during_the_entry_ends_its_wait_counts_its_span_again_and_holds_nothing(
    records: MemoryStoredFileOwnership,
) -> None:
    install_boot("boot-app")
    boot = current_epoch()
    elsewhere = _HeldElsewhere(records)
    await elsewhere.take()
    after: list[tuple[int, bool]] = []
    ran: list[bool] = []

    async def _job() -> None:
        async with fork_gate.job_span_async(timeout=WAIT_TIMEOUT_S):
            try:
                async with stored_file_ownership().held([FILE]):
                    ran.append(True)
            finally:
                after.append((fork_gate.live_spans, bool(boot.waiting)))

    async def _body() -> None:
        await _job()

    request = served_request(boot, _body)
    await poll_until(lambda: bool(boot.waiting))
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(request, WAIT_TIMEOUT_S)
    assert after == [(1, False)]
    assert ran == []
    await elsewhere.let_go()
    assert not records._locks[FILE].locked()


async def test_a_raise_inside_the_held_block_releases_the_record_with_the_wait_already_ended(
    records: MemoryStoredFileOwnership,
) -> None:
    install_boot("boot-app")
    boot = current_epoch()

    waiting_inside: list[bool] = []

    async def _failing_block() -> None:
        async with stored_file_ownership().held([FILE]):
            waiting_inside.append(bool(boot.waiting))
            raise LookupError("the block failed")

    async def _body() -> None:
        with pytest.raises(LookupError, match=r"^the block failed$"):
            await _failing_block()
        assert not records._locks[FILE].locked()

    await asyncio.wait_for(served_request(boot, _body), WAIT_TIMEOUT_S)
    assert waiting_inside == [False]


async def test_a_waiter_with_no_admission_and_no_run_records_nothing(records: MemoryStoredFileOwnership) -> None:
    install_boot("boot-app")
    boot = current_epoch()
    elsewhere = _HeldElsewhere(records)
    await elsewhere.take()
    entered = asyncio.Event()

    async def _delete_from_a_command_line() -> None:
        async with stored_file_ownership().held([FILE]):
            entered.set()

    task = asyncio.create_task(_delete_from_a_command_line())
    await poll_until(lambda: records.waiting[FILE] == 1)
    assert not boot.engaged
    await elsewhere.let_go()
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert entered.is_set()
    assert not boot.engaged


def _stop_waiting_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    stop_waiting = reload_gate_mod.GateParty.stop_waiting

    def _raising(self: reload_gate_mod.GateParty) -> None:
        stop_waiting(self)
        raise RuntimeError("stop_waiting failed")

    monkeypatch.setattr(reload_gate_mod.GateParty, "stop_waiting", _raising)


async def test_a_stop_waiting_that_raises_propagates_with_nothing_held(
    monkeypatch: pytest.MonkeyPatch, records: MemoryStoredFileOwnership
) -> None:
    install_boot("boot-app")
    boot = current_epoch()
    _stop_waiting_raises(monkeypatch)
    ran: list[bool] = []

    async def _body() -> None:
        with pytest.raises(RuntimeError, match=r"^stop_waiting failed$"):
            async with stored_file_ownership().held([FILE]):
                ran.append(True)
        assert not records._locks[FILE].locked()

    await asyncio.wait_for(served_request(boot, _body), WAIT_TIMEOUT_S)
    assert ran == []


async def test_a_stop_waiting_that_raises_after_a_failed_entry_keeps_the_entry_s_error_as_its_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_stored_file_ownership(monkeypatch, _EntryFails())
    install_boot("boot-app")
    boot = current_epoch()
    _stop_waiting_raises(monkeypatch)

    async def _body() -> None:
        with pytest.raises(RuntimeError, match=r"^stop_waiting failed$") as raised:
            async with stored_file_ownership().claim_or_hold(FILE, StoredFileOwnership(owner="y")):
                pass
        context = raised.value.__context__
        assert isinstance(context, RuntimeError)
        assert str(context) == "records unreachable"

    await asyncio.wait_for(served_request(boot, _body), WAIT_TIMEOUT_S)


async def test_a_span_counting_again_past_its_bound_is_logged_at_error_and_the_record_is_held(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    records: MemoryStoredFileOwnership,
    exclusive_fork_gate: ExclusiveForkGateHolder,
) -> None:
    monkeypatch.setattr(reload_gate_mod, "JOB_SPAN_WAIT_SECONDS", _JOB_SPAN_WAIT_S)
    elsewhere = _HeldElsewhere(records)
    await elsewhere.take()
    inside: list[int] = []

    async def _job() -> None:
        async with fork_gate.job_span_async(timeout=WAIT_TIMEOUT_S), stored_file_ownership().held([FILE]):
            inside.append(fork_gate.live_spans)

    with caplog.at_level(logging.ERROR):
        task = asyncio.create_task(_job())
        await poll_until(lambda: records.waiting[FILE] == 1)
        await exclusive_fork_gate.hold()
        await elsewhere.let_go()
        await asyncio.wait_for(task, WAIT_TIMEOUT_S)
        exclusive_fork_gate.release()
    assert inside == [1]
    assert [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR
        and r.getMessage().startswith(f"fork gate: a job span could not enter within {_JOB_SPAN_WAIT_S:.1f}s")
    ]
    assert not records._locks[FILE].locked()


async def test_a_job_cancelled_while_its_span_counts_again_does_not_keep_the_record(
    records: MemoryStoredFileOwnership, exclusive_fork_gate: ExclusiveForkGateHolder
) -> None:
    elsewhere = _HeldElsewhere(records)
    await elsewhere.take()
    ran: list[bool] = []

    async def _job() -> None:
        async with fork_gate.job_span_async(timeout=WAIT_TIMEOUT_S), stored_file_ownership().held([FILE]):
            ran.append(True)

    task = asyncio.create_task(_job())
    await poll_until(lambda: records.waiting[FILE] == 1)
    await exclusive_fork_gate.hold()
    await elsewhere.let_go()
    await poll_until(lambda: records._locks[FILE].locked())
    task.cancel()
    await asyncio.sleep(STAYS_CLEAR_S)
    assert not task.done()
    exclusive_fork_gate.release()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert ran == []
    assert not records._locks[FILE].locked()
    assert fork_gate.live_spans == 0
