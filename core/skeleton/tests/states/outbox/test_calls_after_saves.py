"""A call deferred on a unit that was saved before its commit, on a real database: it waits for every write the unit
made, and does not run while one of them stands failed."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import nullcontext

import pytest
from tai42_contract.states.models import StateContext

from tai42_skeleton.states.context import current_state_context, state_context
from tai42_skeleton.states.outbox import outcome as outcome_mod
from tai42_skeleton.states.outbox.apply import apply_row, run_calls

from ..conftest import REAL_POSTGRES_FIXTURES, ProbeKind
from .conftest import OutboxBed, execute, new_turn, on_turn

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]


@pytest.fixture(autouse=True)
def _in_the_beds_run(bed: OutboxBed) -> Iterator[None]:
    """Every save written in a run named after the bed's state, by which its teardown finds a calls-only row."""
    ambient = current_state_context() or StateContext(door="api:tools", candidates=None, thread=None)
    with state_context(ambient.model_copy(update={"run": bed.state})):
        yield


async def _saved_then_committed(
    bed: OutboxBed, *saved: str, committed: str | None, turn: str | None = None
) -> tuple[list[int], int]:
    """A unit that defers one call and is saved after a write on each of ``saved``, ``committed`` written after the
    last; the saves' ids and the commit's."""
    saves: list[int] = []
    with on_turn(turn, door="api:tools", run=bed.state) if turn is not None else nullcontext():
        async with bed.svc.open_unit() as unit:
            await unit.defer_call("echo", {"x": 1})
            for key in saved:
                await unit.stage([bed.write(bed.subject(key), [{"op": "set", "path": ["n"], "value": 1}])])
                saves.append(int((await bed.svc.save_staged()).outbox_id or 0))
            if committed is not None:
                await unit.stage([bed.write(bed.subject(committed), [{"op": "set", "path": ["n"], "value": 2}])])
            return saves, int((await unit.commit()).outbox_id or 0)


@pytest.mark.parametrize("on_a_turn", [False, True], ids=["no subject named", "a subject named"])
@pytest.mark.parametrize("saved", [("t1",), ("t1", "t2")], ids=["one save", "two saves"])
@pytest.mark.parametrize("committed", [None, "t3"], ids=["calls alone", "calls and a write"])
async def test_a_deferred_call_runs_once_every_save_of_its_unit_is_applied(
    bed: OutboxBed, probe: ProbeKind, on_a_turn: bool, saved: tuple[str, ...], committed: str | None
) -> None:
    turn = new_turn() if on_a_turn else None
    saves, commit = await _saved_then_committed(bed, *saved, committed=committed, turn=turn)
    if committed is not None:
        assert (await apply_row(bed.svc, commit)).outcome == "applied"
    for save in saves:
        await run_calls(bed.svc, commit)
        assert probe.applied == []
        assert (await apply_row(bed.svc, save)).outcome == "applied"

    await run_calls(bed.svc, commit)
    assert [payload["arguments"] for payload, _key in probe.applied] == [{"x": 1}]
    assert await bed.status(commit) is None


async def test_a_deferred_call_does_not_run_while_an_earlier_save_of_its_unit_stands_failed(
    bed: OutboxBed, probe: ProbeKind
) -> None:
    [first, second], commit = await _saved_then_committed(bed, "t1", "t2", committed=None)
    await bed.fail(first)
    assert (await apply_row(bed.svc, second)).outcome == "applied"
    await run_calls(bed.svc, commit)
    assert probe.applied == []
    assert await bed.status(commit) == "calls"

    assert (await bed.svc.retry_pending_save(first)).requeued is True
    await apply_row(bed.svc, first)
    await run_calls(bed.svc, commit)
    assert len(probe.applied) == 1


async def test_a_call_held_for_the_reply_waits_for_the_save_of_the_turn_that_named_its_subject(
    bed: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outcome_mod, "live_states_service", lambda: bed.svc)
    turn = new_turn()
    with on_turn(turn, door="api:tools", run=bed.state):
        async with bed.svc.open_unit() as unit:
            await unit.defer_call_on_outcome("echo", {"x": 1})
            await unit.stage([bed.write(bed.subject(), [{"op": "set", "path": ["n"], "value": 1}])])
            saved = int((await bed.svc.save_staged()).outbox_id or 0)
            await unit.commit()
    [(held,)] = await execute("SELECT id FROM state_outbox WHERE turn_id = %s AND status = 'awaiting_outcome'", (turn,))
    await outcome_mod.release_outcome_writes(turn, "delivered")

    await run_calls(bed.svc, held)
    assert probe.applied == []
    assert (await apply_row(bed.svc, saved)).outcome == "applied"
    await run_calls(bed.svc, held)
    assert [payload["arguments"] for payload, _key in probe.applied] == [{"x": 1, "status": "delivered"}]
