"""What a turn holds for its reply's outcome holds up only other turns, on a real database.

Inside the turn that held them, the rows awaiting its reply hold up nothing: a later tool call of
the same turn enters, reads and saves on their subjects at once, seeing the record without them.
Another turn, and a door outside any turn, still waits for them.
"""

from __future__ import annotations

import pytest
from tai42_contract.states.errors import StatePendingSaveTimeoutError

from tai42_skeleton.states.outbox.apply import apply_row
from tai42_skeleton.states.outbox.drain import run_entry_drain

from ..conftest import REAL_POSTGRES_FIXTURES
from .conftest import OutboxBed, execute, hold_on_outcome, mark_write, new_turn, on_turn, set_states_env

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]


@pytest.fixture(autouse=True)
def _short_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")


async def _awaiting(turn: str) -> int:
    [(row,)] = await execute("SELECT id FROM state_outbox WHERE turn_id = %s AND status = 'awaiting_outcome'", (turn,))
    return row


async def test_a_second_tool_call_of_the_holding_turn_enters_and_reads_at_once(marks: OutboxBed) -> None:
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    seen = []
    with on_turn(turn):
        async with run_entry_drain():
            seen.append(await marks.svc.read(marks.state, marks.subject()))
    # The read serves the record as it stands, without what the turn holds for its reply.
    assert seen == [None]


async def test_a_second_tool_call_of_the_holding_turn_saves_on_the_held_subject(marks: OutboxBed) -> None:
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.stage([marks.write(marks.subject(), [{"op": "set", "path": ["n"], "value": 5}])])
            result = await unit.commit()
    assert result.outbox_id is not None
    assert (await apply_row(marks.svc, int(result.outbox_id))).outcome == "applied"
    with on_turn(turn):
        record = await marks.svc.read(marks.state, marks.subject())
    assert record is not None
    assert record.data == {"n": 5}


async def test_another_turn_still_waits_for_the_held_rows(marks: OutboxBed) -> None:
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    row = await _awaiting(turn)
    with on_turn(new_turn()), pytest.raises(StatePendingSaveTimeoutError, match=f"pending save {row} after 0.3s"):
        async with run_entry_drain():
            pytest.fail("another turn must not enter before the outcome")


async def test_a_read_outside_any_turn_still_waits_for_the_held_rows(marks: OutboxBed) -> None:
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    row = await _awaiting(turn)
    with pytest.raises(StatePendingSaveTimeoutError, match=f"pending save {row} after 0.3s"):
        await marks.svc.read(marks.state, marks.subject())


async def test_a_save_outside_the_holding_turn_on_the_held_key_still_waits_for_the_held_rows(marks: OutboxBed) -> None:
    turn = new_turn()
    # Staged before the hold commits (staging reads the record, and that read would wait), committed after.
    async with marks.svc.open_unit() as unit:
        await unit.stage([marks.write(marks.subject(), [{"op": "set", "path": ["n"], "value": 5}])])
        await hold_on_outcome(marks, turn, mark_write(marks))
        result = await unit.commit()
    row = await _awaiting(turn)
    assert result.outbox_id is not None
    held = await apply_row(marks.svc, int(result.outbox_id))
    assert (held.outcome, held.held_by) == ("awaiting", row)
