"""The run-entry drain on real Postgres: the skip rule, held subjects, waiting for calls, and the deferred-call scope.

A synthetic door: a hand-built :class:`StateContext` whose candidates name the subject, entered
through :func:`run_entry_drain` exactly as ``visit`` and ``dispatch_scope`` enter it. The query
the drain runs per entry (``outbox_outstanding_on_subjects``) is counted by a spy.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from tai42_contract.states.errors import StatePendingSaveFailedError, StatePendingSaveTimeoutError
from tai42_contract.states.models import StateContext, SubjectCandidates
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.outbox import outcome as outcome_mod
from tai42_skeleton.states.outbox.drain import run_entry_drain
from tai42_skeleton.states.outbox.keys import subject_key
from tai42_skeleton.states.outbox.metrics import outbox_metrics

from ..conftest import REAL_POSTGRES_FIXTURES
from ..guarded_writes import guarded
from .conftest import OutboxBed, execute, hold_on_outcome, mark_write, new_turn, on_turn, set_states_env

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]


def _set(field: str, value: Any) -> dict[str, Any]:
    return {"op": "set", "path": [field], "value": value}


def _ctx(key: str) -> StateContext:
    return StateContext(
        door="api:tools",
        candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={"thread": key}),
        thread=None,
    )


@contextmanager
def _door(key: str) -> Iterator[None]:
    with state_context(_ctx(key)):
        yield


@pytest.fixture
def queries(bed: OutboxBed, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Every subject-key set a drain queried, in order."""
    seen: list[list[str]] = []
    real = bed.svc._store.outbox_outstanding_on_subjects

    async def spy(keys: Any) -> Any:
        seen.append(sorted(keys))
        return await real(keys)

    monkeypatch.setattr(bed.svc._store, "outbox_outstanding_on_subjects", spy)
    return seen


def _key(name: str) -> str:
    return subject_key("agent", "a", "thread", name)


async def test_a_nested_entry_on_the_same_task_and_subject_runs_no_query(bed: OutboxBed, queries: list) -> None:
    with _door("A"):
        async with run_entry_drain(), run_entry_drain():
            pass
    assert queries == [[_key("A")]]


async def test_a_nested_entry_naming_a_new_subject_drains_only_that_subject(bed: OutboxBed, queries: list) -> None:
    with _door("A"):
        async with run_entry_drain():
            with _door("B"):
                async with run_entry_drain():
                    pass
    assert queries == [[_key("A")], [_key("B")]]


async def test_a_child_task_drains_its_own_subject_before_its_body(bed: OutboxBed, queries: list) -> None:
    row = await bed.enqueue(bed.write(bed.subject("B"), [_set("n", 1)]))
    seen: list[str | None] = []

    async def _child() -> None:
        with _door("B"):
            async with run_entry_drain():
                seen.append(await bed.status(row))

    with _door("A"):
        async with run_entry_drain():
            await asyncio.create_task(_child())
    assert seen == [None]  # the save on B landed before the child's body ran
    assert queries == [[_key("A")], [_key("B")]]


async def test_a_child_task_on_the_parents_own_subject_re_checks_it(bed: OutboxBed, queries: list) -> None:
    async def _child() -> None:
        async with run_entry_drain():
            pass

    with _door("A"):
        async with run_entry_drain():
            await asyncio.create_task(_child())
            await asyncio.gather(_child(), _child())
    assert queries == [[_key("A")]] * 4  # the parent once, the created task and each gathered task once


async def test_a_root_task_spawned_inside_an_entry_drains_again(bed: OutboxBed, queries: list) -> None:
    async def _root() -> None:
        with _door("A"):
            async with run_entry_drain():
                pass

    with _door("A"):
        async with run_entry_drain():
            await spawn_root_task(_root())
    assert queries == [[_key("A")], [_key("A")]]


async def test_a_door_with_nothing_forwarded_drains_nothing(bed: OutboxBed, queries: list) -> None:
    async with run_entry_drain():
        pass
    assert queries == []


async def test_the_entry_on_a_subject_held_behind_a_failed_save_raises_at_once(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    failed, _held = await bed.enqueue_together(
        [bed.write(bed.subject("A"), [_set("n", 1)])],
        [bed.write(bed.subject("A"), [_set("n", 2)]), bed.write(bed.subject("B"), [_set("n", 3)])],
    )
    await bed.fail(failed)
    with _door("B"), pytest.raises(StatePendingSaveFailedError) as raised:
        async with run_entry_drain():
            pytest.fail("the body must not run on a held subject")
    assert raised.value.extra == {"save_id": str(failed)}
    assert f"held behind failed pending save {failed}" in str(raised.value)


async def test_the_entry_on_a_calls_row_behind_a_failed_row_raises_at_once(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, probe: Any
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    # A failed save on subject A; then a calls row whose subjects are B and A.
    failed = await bed.enqueue(bed.write(bed.subject("A"), [_set("n", 1)]))
    await bed.fail(failed)
    with state_context(
        StateContext(
            door="api:tools",
            candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={"thread": "B", "person": "x"}),
            thread=None,
        )
    ):
        calls_row = await bed.enqueue(calls=(("echo", {}),))
    await execute(
        "UPDATE state_outbox SET subject_keys = subject_keys || %s::text[] WHERE id = %s", ([_key("A")], calls_row)
    )
    with _door("B"), pytest.raises(StatePendingSaveFailedError) as raised:
        async with run_entry_drain():
            pass
    assert raised.value.extra == {"save_id": str(failed)}


async def test_the_entry_waits_for_a_running_call_and_proceeds_when_it_is_deleted(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, probe: Any
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_POLL_SECONDS="0.02")
    with _door("A"):
        row = await bed.enqueue(calls=(("echo", {}),))
    await execute("UPDATE state_outbox SET status = 'running', claimed_by = 'other' WHERE id = %s", (row,))
    entered = asyncio.Event()

    async def _enter() -> None:
        with _door("A"):
            async with run_entry_drain():
                entered.set()

    waiter = asyncio.create_task(_enter())
    await asyncio.sleep(0.2)
    assert not entered.is_set()
    await execute("DELETE FROM state_outbox WHERE id = %s", (row,))
    await asyncio.wait_for(waiter, WAIT_TIMEOUT_S)
    assert entered.is_set()


async def test_a_running_call_past_the_deadline_times_out_naming_it_and_the_wait_is_measured(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, probe: Any
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    with _door("A"):
        row = await bed.enqueue(calls=(("echo", {}),))
    await execute("UPDATE state_outbox SET status = 'running', claimed_by = 'other' WHERE id = %s", (row,))
    metrics = outbox_metrics()
    waits, seconds = metrics.drain_waits.labels("run_entry"), metrics.drain_wait_seconds.labels("run_entry")
    before = (waits._value.get(), seconds._sum.get())
    with _door("A"), pytest.raises(StatePendingSaveTimeoutError, match=f"still has pending save {row} after 0.3s"):
        async with run_entry_drain():
            pass
    assert waits._value.get() == before[0] + 1
    assert seconds._sum.get() >= before[1] + 0.3


# -- a save awaiting its reply's outcome -----------------------------------------------------------


async def _awaiting_row(marks: OutboxBed) -> tuple[str, int]:
    """A turn holding one mark for its reply's outcome, and its awaiting row's id."""
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    [(row,)] = await execute("SELECT id FROM state_outbox WHERE turn_id = %s AND status = 'awaiting_outcome'", (turn,))
    return turn, row


async def test_the_entry_waits_for_a_held_outcome_and_reads_its_mark_once_released(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_POLL_SECONDS="0.02")
    turn, _row = await _awaiting_row(marks)
    seen: list[Any] = []

    async def _enter() -> None:
        with on_turn(None, door="api:tools"):
            async with run_entry_drain():
                seen.append(await marks.svc.read(marks.state, marks.subject()))

    waiter = asyncio.create_task(_enter())
    await asyncio.sleep(0.2)
    assert seen == []
    await outcome_mod.release_outcome_writes(turn, "delivered")
    await asyncio.wait_for(waiter, WAIT_TIMEOUT_S)
    assert [record.data for record in seen] == [{"m": {"note": "asked:delivered", "n": 1}}]


async def test_a_held_outcome_past_the_deadline_times_out_naming_it(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    _turn, row = await _awaiting_row(marks)
    with (
        on_turn(None, door="api:tools"),
        pytest.raises(StatePendingSaveTimeoutError, match=f"pending save {row} after 0.3s"),
    ):
        async with run_entry_drain():
            pytest.fail("the body must not run before the outcome")


async def test_a_waiting_entry_enters_at_once_when_the_held_turn_parks(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="30", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.02")
    turn, _row = await _awaiting_row(marks)
    seen: list[Any] = []

    async def _enter() -> None:
        with on_turn(None, door="api:tools"):
            async with run_entry_drain():
                seen.append(await marks.svc.read(marks.state, marks.subject()))

    waiter = asyncio.create_task(_enter())
    await asyncio.sleep(0.2)
    assert seen == []
    # The holding turn lands with its reply pending: what it held parks and holds up nothing.
    assert await outcome_mod.park_outcome_writes(turn) == 1
    await asyncio.wait_for(waiter, WAIT_TIMEOUT_S)
    assert seen == [None]


async def test_a_waiting_entry_raises_at_once_when_the_released_save_fails(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="30", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.02")
    turn, row = await _awaiting_row(marks)

    async def _enter() -> None:
        with on_turn(None, door="api:tools"):
            async with run_entry_drain():
                pytest.fail("the body must not run on a failed save")

    waiter = asyncio.create_task(_enter())
    await asyncio.sleep(0.2)
    # The program the held write names is gone by the time the outcome lands: its apply fails. The row goes straight
    # through the store, since a detach waits for the held save.
    declaration = await marks.svc.served_declaration(marks.state)
    store = marks.svc._store
    template = declaration["attachments"][0]["template"]
    await guarded(store, store.delete_attachment, marks.state, template, effective_schema=declaration["schema"])
    await outcome_mod.release_outcome_writes(turn, "delivered")
    with pytest.raises(StatePendingSaveFailedError) as raised:
        await asyncio.wait_for(waiter, WAIT_TIMEOUT_S)
    assert raised.value.extra == {"save_id": str(row)}
