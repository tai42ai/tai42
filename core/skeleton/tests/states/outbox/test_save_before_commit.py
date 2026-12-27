"""A unit saved before its commit, on a real database: the save is a row of its own, ordered before every write made
after it and before what the turn holds for its reply."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.states.models import StateContext, WriteOrigin

from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.states.context import state_context

from ..conftest import REAL_POSTGRES_FIXTURES
from .conftest import OutboxBed, execute, hold_on_outcome, mark_write, new_turn, on_turn

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]


def _set(field: str, value: Any) -> dict[str, Any]:
    return {"op": "set", "path": [field], "value": value}


async def _data(bed: OutboxBed, key: str = "t1") -> dict[str, Any] | None:
    record = await bed.svc.read(bed.state, bed.subject(key))
    return None if record is None else record.data


async def _save_elsewhere(bed: OutboxBed, ops: list[dict[str, Any]]) -> int:
    """Commit ``ops`` on the subject ``t1`` from a root of execution of its own, which holds no unit."""

    async def _entered() -> int:
        with state_context(StateContext(door=API_TOOLS_DOOR.name, candidates=None, thread=None)):
            return await bed.enqueue(bed.write(bed.subject(), ops))

    return await spawn_root_task(_entered())


async def test_the_save_the_later_writes_and_the_commit_land_in_the_order_they_were_written(bed: OutboxBed) -> None:
    async with bed.svc.open_unit() as unit:
        await unit.stage([bed.write(bed.subject(), [_set("note", "outer"), _set("n", 1)])])
        saved = int((await bed.svc.save_staged()).outbox_id or 0)
        elsewhere = await _save_elsewhere(bed, [_set("note", "elsewhere")])
        await unit.stage([bed.write(bed.subject(), [_set("n", 2)])])
        committed = int((await unit.commit()).outbox_id or 0)

    assert saved < elsewhere < committed
    assert await _data(bed) == {"note": "elsewhere", "n": 2}


async def test_what_the_turn_holds_for_its_reply_orders_after_the_save_and_the_commit(marks: OutboxBed) -> None:
    turn = new_turn()
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.stage(
                [marks.write(marks.subject(), [_set("n", 1)])], on_outcome=[mark_write(marks, "held before the save")]
            )
            saved = int((await marks.svc.save_staged()).outbox_id or 0)
            awaiting = "SELECT id FROM state_outbox WHERE turn_id = %s AND status = 'awaiting_outcome'"
            assert await execute(awaiting, (turn,)) == []
            await unit.stage([marks.write(marks.subject(), [_set("n", 2)])])
            result = await unit.commit()

    assert result.outcome_writes == 1
    [(held,)] = await execute(awaiting, (turn,))
    assert saved < int(result.outbox_id or 0) < held


async def test_a_save_leaves_what_the_turn_held_before_it_parked_to_the_commit(marks: OutboxBed) -> None:
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    assert await marks.svc._store.outbox_park(turn) == 1
    of_turn = "SELECT id, status FROM state_outbox WHERE turn_id = %s AND status IN ('parked', 'awaiting_outcome')"
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.stage([marks.write(marks.subject(), [_set("n", 1)])])
            saved = int((await marks.svc.save_staged()).outbox_id or 0)
            assert [status for _row, status in await execute(of_turn, (turn,))] == ["parked"]
            await unit.commit()

    [(rearmed, status)] = await execute(of_turn, (turn,))
    assert status == "awaiting_outcome"
    assert saved < rearmed


async def test_a_save_through_a_merged_name_holds_a_survivor_that_has_no_record(bed: OutboxBed) -> None:
    try:
        await bed.svc.fold(
            bed.state, bed.subject("old"), bed.subject("new"), "switch", origin=WriteOrigin(consumer="c")
        )
        await bed.enqueue(bed.write(bed.subject("old"), [_set("n", 1)]))
        # The save is held back from dispatch: the read applies it first because it holds the survivor.
        assert await _data(bed, "new") == {"n": 1}
    finally:
        await execute("DELETE FROM state_subject_aliases WHERE state = %s", (bed.state,))
