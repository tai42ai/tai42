"""What a turn held for its reply while that reply is left to a later execution, on a real database.

A turn landing with its reply pending parks its held rows: parked, they hold up nothing — a read,
a save and a drain on their subjects proceed. The turn's next commit, or its reply about to be
sent, re-arms them as awaiting, ordered after the turn's own save and before what it holds next.
A parked row is released or finished unmade as an awaiting one is, and is listed and discarded at
the operator door.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.outcome_settle import settle_outcome_writes
from tai42_skeleton.conversations.thread_ids import route_thread_id
from tai42_skeleton.states.outbox import outcome as outcome_mod
from tai42_skeleton.states.outbox.apply import apply_row
from tai42_skeleton.states.outbox.drain import run_entry_drain
from tai42_skeleton.states.outbox.keys import target_key

from ..conftest import REAL_POSTGRES_FIXTURES
from .conftest import OutboxBed, execute, hold_on_outcome, mark_write, new_turn, on_turn, set_states_env

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]


async def _held(turn_id: str) -> list[tuple[int, str]]:
    """``(id, status)`` of every row held for ``turn_id``'s reply, in id order."""
    return await execute(
        "SELECT id, status FROM state_outbox WHERE turn_id = %s AND status IN ('awaiting_outcome', 'parked') "
        "ORDER BY id",
        (turn_id,),
    )


def _reply_pending(turn_id: str) -> ConversationRecord:
    """A client turn's record landing silent, its reply left to a later execution."""
    now = time.time()
    return ConversationRecord(
        message_id=turn_id,
        route_name="line",
        door="channel:twilio",
        thread_id=route_thread_id("line", "+15550002222"),
        client_address="+15550002222",
        our_identity="+15550001111",
        origin="client",
        inbound_text="hello",
        delivery_status=DeliveryStatus.SILENT,
        reply_pending=True,
        created_at=now,
        updated_at=now,
    )


async def _parked(marks: OutboxBed) -> tuple[str, int]:
    """A turn holding one mark, landed with its reply pending; the turn and its parked row's id."""
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    await settle_outcome_writes(_reply_pending(turn))
    [(row_id, status)] = await _held(turn)
    assert status == "parked"
    return turn, row_id


async def _stored(bed: OutboxBed, key: str = "t1") -> list[tuple[Any, ...]]:
    return await execute("SELECT data FROM state_records WHERE state = %s AND subject_key = %s", (bed.state, key))


# -- parking ---------------------------------------------------------------------------------------


async def test_a_turn_landing_with_its_reply_pending_parks_what_it_held(marks: OutboxBed) -> None:
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    [(row_id, status)] = await _held(turn)
    assert status == "awaiting_outcome"
    await settle_outcome_writes(_reply_pending(turn))
    assert await _held(turn) == [(row_id, "parked")]
    assert await _stored(marks) == []


async def test_a_parked_row_holds_up_no_read_on_its_subject(marks: OutboxBed, monkeypatch: pytest.MonkeyPatch) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    await _parked(marks)
    # A read serves the record as it stands, without the parked writes.
    assert await marks.svc.read(marks.state, marks.subject()) is None


async def test_a_parked_row_holds_up_no_save_on_its_key(marks: OutboxBed, monkeypatch: pytest.MonkeyPatch) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    await _parked(marks)
    younger = await marks.enqueue(marks.write(marks.subject(), [{"op": "set", "path": ["n"], "value": 5}]))
    assert (await apply_row(marks.svc, younger)).outcome == "applied"
    record = await marks.svc.read(marks.state, marks.subject())
    assert record is not None
    assert record.data == {"n": 5}


async def test_a_parked_row_holds_up_no_entry_drain_of_another_turn(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    await _parked(marks)
    entered = False
    with on_turn(new_turn()):
        async with run_entry_drain():
            entered = True
    assert entered


# -- re-arming -------------------------------------------------------------------------------------


async def test_the_turns_next_commit_re_arms_its_parked_rows_after_its_save_and_before_its_new_hold(
    marks: OutboxBed,
) -> None:
    turn, parked = await _parked(marks)
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.stage([marks.write(marks.subject("t2"), [{"op": "set", "path": ["n"], "value": 5}])])
            await unit.stage([], on_outcome=[mark_write(marks, "again")])
            result = await unit.commit()
    assert result.outbox_id is not None
    [(rearmed, first), (fresh, second)] = await _held(turn)
    assert (first, second) == ("awaiting_outcome", "awaiting_outcome")
    assert int(result.outbox_id) < rearmed < fresh
    assert parked < rearmed
    [(labels,)] = await execute(
        "SELECT array_agg(records->0->'write'->'input'->>'label' ORDER BY id) FROM state_outbox "
        "WHERE turn_id = %s AND status = 'awaiting_outcome'",
        (turn,),
    )
    assert labels == ["asked", "again"]
    # One landing releases both: what the turn held before the park applies first, then what it held after.
    await outcome_mod.release_outcome_writes(turn, "delivered")
    record = await marks.svc.read(marks.state, marks.subject())
    assert record is not None
    assert record.data == {"m": {"note": "again:delivered", "n": 2}}


async def test_a_commit_of_the_turn_with_nothing_staged_still_re_arms(marks: OutboxBed) -> None:
    turn, _row = await _parked(marks)
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            result = await unit.commit()
    assert result.outbox_id is None
    assert [status for _id, status in await _held(turn)] == ["awaiting_outcome"]


async def test_a_commit_of_no_turn_or_of_another_turn_re_arms_nothing(marks: OutboxBed) -> None:
    turn, row_id = await _parked(marks)
    await marks.enqueue(marks.write(marks.subject("t2"), [{"op": "set", "path": ["n"], "value": 5}]))
    assert await _held(turn) == [(row_id, "parked")]
    with on_turn(new_turn()):
        async with marks.svc.open_unit() as unit:
            await unit.stage([marks.write(marks.subject("t2"), [{"op": "set", "path": ["n"], "value": 6}])])
            await unit.commit()
    assert await _held(turn) == [(row_id, "parked")]


async def test_a_re_arm_at_the_commit_leaves_nothing_for_the_send_to_re_arm(marks: OutboxBed) -> None:
    turn, _row = await _parked(marks)
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.commit()
    [rearmed] = await _held(turn)
    assert await outcome_mod.rearm_outcome_writes(turn) == 0
    assert await _held(turn) == [rearmed]


async def test_a_turn_with_nothing_parked_commits_as_before(marks: OutboxBed) -> None:
    turn = new_turn()
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.stage([marks.write(marks.subject("t2"), [{"op": "set", "path": ["n"], "value": 5}])])
            result = await unit.commit()
    assert result.outbox_id is not None
    assert await _held(turn) == []


async def test_the_reply_about_to_be_sent_re_arms_the_parked_rows(marks: OutboxBed) -> None:
    turn, parked = await _parked(marks)
    assert await outcome_mod.rearm_outcome_writes(turn) == 1
    [(rearmed, status)] = await _held(turn)
    assert status == "awaiting_outcome"
    assert rearmed > parked
    # A second re-arm finds nothing parked.
    assert await outcome_mod.rearm_outcome_writes(turn) == 0


async def test_re_armed_rows_hold_up_a_younger_save_until_released_and_apply_in_order(marks: OutboxBed) -> None:
    turn, _parked_id = await _parked(marks)
    # Staged before the re-arm (staging reads the record, and that read would wait), committed after.
    async with marks.svc.open_unit() as unit:
        await unit.stage([marks.write(marks.subject(), [{"op": "set", "path": ["n"], "value": 5}])])
        await outcome_mod.rearm_outcome_writes(turn)
        result = await unit.commit()
    [(rearmed, _status)] = await _held(turn)
    assert result.outbox_id is not None
    younger = int(result.outbox_id)
    assert rearmed < younger
    held = await apply_row(marks.svc, younger)
    assert (held.outcome, held.held_by) == ("awaiting", rearmed)
    await outcome_mod.release_outcome_writes(turn, "delivered")
    assert (await apply_row(marks.svc, younger)).outcome == "applied"
    record = await marks.svc.read(marks.state, marks.subject())
    assert record is not None
    assert record.data == {"m": {"note": "asked:delivered", "n": 1}, "n": 5}


async def test_re_armed_rows_park_again_when_the_turn_lands_with_its_reply_pending_again(marks: OutboxBed) -> None:
    turn, _row = await _parked(marks)
    await outcome_mod.rearm_outcome_writes(turn)
    [(rearmed, _status)] = await _held(turn)
    await settle_outcome_writes(_reply_pending(turn))
    assert await _held(turn) == [(rearmed, "parked")]


# -- moving to the resumer's turn ------------------------------------------------------------------


async def test_a_rekey_moves_a_parked_row_parked_and_the_park_turn_has_nothing_left_to_park(
    marks: OutboxBed,
) -> None:
    park, row_id = await _parked(marks)
    resumer = new_turn()
    assert await outcome_mod.rekey_outcome_writes(park, resumer, []) == 1
    assert await _held(park) == []
    assert await _held(resumer) == [(row_id, "parked")]
    await settle_outcome_writes(_reply_pending(park))
    assert await _held(resumer) == [(row_id, "parked")]


# -- settling a parked row -------------------------------------------------------------------------


async def test_a_parked_row_is_released_with_the_status(marks: OutboxBed) -> None:
    turn, _row = await _parked(marks)
    await outcome_mod.release_outcome_writes(turn, "delivered")
    assert await _held(turn) == []
    record = await marks.svc.read(marks.state, marks.subject())
    assert record is not None
    assert record.data == {"m": {"note": "asked:delivered", "n": 1}}


async def test_a_parked_row_is_finished_unmade(marks: OutboxBed) -> None:
    turn, _row = await _parked(marks)
    assert await outcome_mod.finish_outcome_writes_unmade(turn) == 1
    assert await _held(turn) == []
    assert await _stored(marks) == []


# -- under a conversation target ------------------------------------------------------------------


async def test_a_parked_row_is_a_save_under_its_target_that_an_erase_drain_names(marks: OutboxBed) -> None:
    target = f"T{marks.state}"
    turn = new_turn()
    write = mark_write(marks).model_copy(update={"subject": marks.subject(target_kind="tool", target_name=target)})
    await hold_on_outcome(marks, turn, write)
    await settle_outcome_writes(_reply_pending(turn))
    [(row_id, status)] = await _held(turn)
    assert status == "parked"

    rows = await marks.svc._store.outbox_outstanding_on_targets([target_key("tool", target)])
    assert [(row[0], row[1]) for row in rows] == [(row_id, "parked")]
    assert await marks.svc.drain_saves_for_erase("tool", target, [("thread", "t1")]) == [
        f"pending state save {row_id} under target tool/{target} holds writes of a parked turn until the "
        "turn sends its reply; an operator may discard it"
    ]
    assert await _held(turn) == [(row_id, "parked")]


# -- the operator door -----------------------------------------------------------------------------


async def test_the_operator_door_lists_counts_and_discards_a_parked_row(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_skeleton.states.service import pending_saves as pending_mod

    async def _notify(message: str, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(pending_mod, "notify_failed_save", _notify)
    turn, row_id = await _parked(marks)
    rows, counts = await marks.svc.list_pending_saves(status="parked", limit=500, before=None)
    assert row_id in [row.id for row in rows]
    assert {row.status for row in rows} == {"parked"}
    assert counts["parked"] >= 1
    retried = await marks.svc.retry_pending_save(row_id)
    assert retried.requeued is False
    discarded = await marks.svc.discard_pending_save(row_id, principal="ops-key")
    assert discarded is not None
    assert discarded.id == row_id
    assert await _held(turn) == []
