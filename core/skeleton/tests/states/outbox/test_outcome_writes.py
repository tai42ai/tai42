"""What a conversation turn holds for its reply's outcome, on a real database.

Held at stage (checked), written as one ``awaiting_outcome`` pending save in the turn's save
transaction, ordered in each record key's FIFO, released with the reply's first announced status and
applied with it, finished unmade, moved to the resumer's turn parked, and listed and discarded at
the operator door while it awaits the outcome. Calls held the same way run with the status.
"""

from __future__ import annotations

import asyncio
import contextvars
import time
import uuid
from typing import Any

import pytest
from tai42_contract.states import AttachBody, OutcomeWriteRefusedError, StateTemplateDocument
from tai42_contract.states.errors import DeferredCallRefusedError, StatePendingSaveFailedError, ValueValidationError
from tai42_contract.states.models import (
    StateBatchWrite,
    WriteOrigin,
)

from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.outcome_settle import settle_outcome_writes
from tai42_skeleton.conversations.thread_ids import route_thread_id
from tai42_skeleton.states.outbox import loud as loud_mod
from tai42_skeleton.states.outbox import outcome as outcome_mod
from tai42_skeleton.states.outbox.apply import apply_row, run_calls
from tai42_skeleton.states.outbox.drain import outbox_apply_scope, run_entry_drain
from tai42_skeleton.states.outbox.keys import record_key, subject_key_of
from tai42_skeleton.states.outbox.metrics import outbox_metrics

from ..._fakes.caller_identity import deployment_caller
from ..conftest import REAL_POSTGRES_FIXTURES, ProbeKind
from .conftest import OutboxBed, execute, hold_on_outcome, mark_write, new_turn, on_turn

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]


async def _rows(turn_id: str) -> list[tuple[Any, ...]]:
    """``(id, status, landed_status, records, calls)`` of every row ``turn_id`` holds or released, in id order."""
    return await execute(
        "SELECT id, status, landed_status, records, calls FROM state_outbox WHERE turn_id = %s "
        "AND (status IN ('awaiting_outcome', 'parked') OR landed_status IS NOT NULL) ORDER BY id",
        (turn_id,),
    )


async def _stored(bed: OutboxBed, key: str = "t1") -> list[tuple[Any, ...]]:
    """The stored record rows of ``key``, read past the outbox (a service read waits on an awaiting row)."""
    return await execute("SELECT data FROM state_records WHERE state = %s AND subject_key = %s", (bed.state, key))


async def _younger_than(bed: OutboxBed, hold: Any) -> int:
    """A plain save on the bed's subject, staged before ``hold`` commits and committed after it.

    Staging reads the record, and a read waits on an awaiting row; staged first, its row still
    lands behind the held set in the key's FIFO.
    """
    async with bed.svc.open_unit() as unit:
        await unit.stage([bed.write(bed.subject(), [{"op": "set", "path": ["n"], "value": 5}])])
        await hold
        result = await unit.commit()
    return int(result.outbox_id or 0)


async def _note(bed: OutboxBed, key: str = "t1") -> dict[str, Any] | None:
    record = await bed.svc.read(bed.state, bed.subject(key))
    return None if record is None else record.data


# -- holding ---------------------------------------------------------------------------------------


async def test_a_held_set_is_one_awaiting_row_after_the_save_and_keyed_on_the_turn(marks: OutboxBed) -> None:
    turn = new_turn()
    with on_turn(turn, run="run-1"):
        async with marks.svc.open_unit() as unit:
            await unit.stage([marks.write(marks.subject("other"), [{"op": "set", "path": ["n"], "value": 5}])])
            await unit.stage([], on_outcome=[mark_write(marks), mark_write(marks)])
            result = await unit.commit()
    assert result.outcome_writes == 2
    assert result.outbox_id is not None
    [(row_id, status, landed, records, calls)] = await _rows(turn)
    assert row_id > int(result.outbox_id)
    # The save row is the turn's too: the turn's own writes are not held up by what it holds.
    assert await execute("SELECT turn_id FROM state_outbox WHERE id = %s", (int(result.outbox_id),)) == [(turn,)]
    assert (status, landed, calls) == ("awaiting_outcome", None, [])
    [(record_keys, subject_keys, targets, run_id)] = await execute(
        "SELECT record_keys, subject_keys, targets, run_id FROM state_outbox WHERE id = %s", (row_id,)
    )
    assert record_keys == [record_key(marks.state, marks.subject())]
    assert subject_key_of(marks.subject()) in subject_keys
    assert targets == sorted(set(targets))
    assert run_id == "run-1"
    assert [item["write"]["op_id"] for item in records] == [None, None]
    assert all(item["completed_origin"]["turn_id"] == turn for item in records)
    # Nothing of the held write is applied before the outcome.
    assert await _stored(marks) == []


async def test_an_author_op_id_is_kept(marks: OutboxBed) -> None:
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks).model_copy(update={"op_id": "mine-1"}))
    [(_id, _status, _landed, records, _calls)] = await _rows(turn)
    assert records[0]["write"]["op_id"] == "mine-1"


async def test_a_failed_awaiting_insert_rolls_the_save_back_with_it(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn = new_turn()

    async def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("awaiting insert failed")

    monkeypatch.setattr(marks.svc._store, "outbox_insert_awaiting", _boom)
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.stage([marks.write(marks.subject("t2"), [{"op": "set", "path": ["n"], "value": 5}])])
            await unit.stage([], on_outcome=[mark_write(marks)])
            with pytest.raises(RuntimeError, match="awaiting insert failed"):
                await unit.commit()
    assert await execute("SELECT id FROM state_outbox WHERE states @> ARRAY[%s]::text[]", (marks.state,)) == []


async def test_a_discarded_unit_drops_the_held_writes(marks: OutboxBed) -> None:
    turn = new_turn()
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.stage([], on_outcome=[mark_write(marks)])
            await unit.discard()
    assert await _rows(turn) == []


@pytest.mark.parametrize(
    ("door", "turn_id", "match"),
    [
        ("api:tools", None, r"needs a conversation turn.*door: api:tools, no turn\)"),
        ("channel:twilio", None, r"door: channel:twilio, no turn"),
    ],
)
async def test_a_write_off_a_conversation_turn_is_refused(
    marks: OutboxBed, door: str, turn_id: str | None, match: str
) -> None:
    with on_turn(turn_id, door=door):
        async with marks.svc.open_unit() as unit:
            with pytest.raises(OutcomeWriteRefusedError, match=match):
                await unit.stage([], on_outcome=[mark_write(marks)])
            await unit.discard()


async def test_a_write_with_no_state_context_is_refused(marks: OutboxBed) -> None:
    async def hold() -> None:
        async with marks.svc.open_unit() as unit:
            with pytest.raises(OutcomeWriteRefusedError, match=r"door: none"):
                await unit.stage([], on_outcome=[mark_write(marks)])
            await unit.discard()

    await asyncio.create_task(hold(), context=contextvars.Context())


@pytest.mark.parametrize(
    ("write_of", "match"),
    [
        (lambda bed: mark_write(bed, input_={"label": "a", "status": "sent"}), "must not carry 'status'"),
        (lambda bed: mark_write(bed, input_=["a"]), "carries an object input, got list"),
        (
            lambda bed: StateBatchWrite(
                state=bed.state,
                subject=bed.subject(),
                ops=[{"op": "set", "path": ["n"], "value": 1}],
                origin=WriteOrigin(consumer="c"),
            ),
            "names a template_jq program",
        ),
        (lambda bed: mark_write(bed, input_={}), r"input missing \['label'\]"),
        (lambda bed: mark_write(bed, input_={"label": "a", "extra": 1}), r"\['extra'\] not declared"),
    ],
)
async def test_a_write_the_outcome_cannot_complete_is_refused_and_nothing_is_held(
    marks: OutboxBed, write_of: Any, match: str
) -> None:
    turn = new_turn()
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.stage([], on_outcome=[mark_write(marks)])
            with pytest.raises(OutcomeWriteRefusedError, match=match):
                await unit.stage([], on_outcome=[mark_write(marks, "second"), write_of(marks)])
            result = await unit.commit()
    # All or nothing: the refused call held none of its writes.
    assert result.outcome_writes == 1


async def test_a_write_whose_program_declares_params_but_not_status_is_refused_and_nothing_is_held(
    marks: OutboxBed,
) -> None:
    template = f"tp-{uuid.uuid4().hex[:12]}"
    with deployment_caller():
        await marks.svc.put_template(
            StateTemplateDocument.model_validate(
                {
                    "name": template,
                    "schema": {"type": "object", "properties": {"tag": {"type": "string"}}},
                    "template_jq": {
                        "tag": {
                            "purpose": "update",
                            "params": ["label"],
                            "writes": [["tag"]],
                            "jq": {"content": '[{op: "set", path: ["tag"], value: $input.label}]'},
                        },
                    },
                }
            ),
            replace=False,
        )
    try:
        await marks.svc.attach(marks.state, template, AttachBody(path=["t"]))
        tag = mark_write(marks).model_copy(update={"template_jq": "tag"})
        with on_turn(new_turn()):
            async with marks.svc.open_unit() as unit:
                with pytest.raises(OutcomeWriteRefusedError, match=r"declares params \['label'\] but not 'status'"):
                    await unit.stage([], on_outcome=[tag])
                result = await unit.commit()
        assert result.outcome_writes == 0
    finally:
        await execute("DELETE FROM state_attachments WHERE state = %s AND template = %s", (marks.state, template))
        await execute("DELETE FROM state_templates WHERE name = %s", (template,))


async def test_a_hold_in_a_deferred_call_is_refused_and_one_in_a_run_it_resumes_is_kept(
    marks: OutboxBed, probe: ProbeKind
) -> None:
    deferring, resumed = new_turn(), new_turn()
    with on_turn(deferring), outbox_apply_scope(1, frozenset(), "claim-1"):
        async with marks.svc.open_unit() as unit:
            with pytest.raises(OutcomeWriteRefusedError, match="deferred call"):
                await unit.stage([], on_outcome=[mark_write(marks)])
            with pytest.raises(OutcomeWriteRefusedError, match="deferred call"):
                await unit.defer_call_on_outcome("nudge", {})
            await unit.commit()
        await spawn_root_task(hold_on_outcome(marks, resumed, mark_write(marks)))
    assert await _rows(deferring) == []
    assert [row[1] for row in await _rows(resumed)] == ["awaiting_outcome"]


async def test_a_write_held_through_a_merged_name_holds_a_survivor_that_has_no_record(marks: OutboxBed) -> None:
    try:
        await marks.svc.fold(
            marks.state, marks.subject("old"), marks.subject("new"), "switch", origin=WriteOrigin(consumer="c")
        )
        turn = new_turn()
        await hold_on_outcome(marks, turn, mark_write(marks, key="old"))
        [(_id, _status, _landed, _records, _calls)] = await _rows(turn)
        [(record_keys,)] = await execute("SELECT record_keys FROM state_outbox WHERE turn_id = %s", (turn,))
        assert record_key(marks.state, marks.subject("new")) in record_keys
    finally:
        await execute("DELETE FROM state_subject_aliases WHERE state = %s", (marks.state,))


# -- a write set staging some writes and holding the rest -----------------------------------------


async def test_a_write_set_stages_its_result_writes_and_holds_its_outcome_writes_together(marks: OutboxBed) -> None:
    turn = new_turn()
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            results = await unit.stage(
                [marks.write(marks.subject(), [{"op": "set", "path": ["n"], "value": 1}])],
                on_outcome=[mark_write(marks)],
            )
            result = await unit.commit()
    assert [r.applied for r in results] == [True]
    assert result.outbox_id is not None
    assert result.outcome_writes == 1


async def test_a_write_set_whose_result_write_is_refused_holds_none_of_its_outcome_writes(marks: OutboxBed) -> None:
    turn = new_turn()
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            with pytest.raises(ValueValidationError):
                await unit.stage(
                    [marks.write(marks.subject(), [{"op": "set", "path": ["n"], "value": "not a number"}])],
                    on_outcome=[mark_write(marks)],
                )
            result = await unit.commit()
    assert (result.outbox_id, result.outcome_writes) == (None, 0)
    assert await _rows(turn) == []


async def test_a_write_set_whose_outcome_write_is_refused_stages_none_of_its_result_writes(marks: OutboxBed) -> None:
    turn = new_turn()
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            with pytest.raises(OutcomeWriteRefusedError):
                await unit.stage(
                    [marks.write(marks.subject(), [{"op": "set", "path": ["n"], "value": 1}])],
                    on_outcome=[mark_write(marks, input_={"label": "a", "status": "sent"})],
                )
            # The refused set's result write is not served to the scope's own reads either.
            assert await marks.svc.read(marks.state, marks.subject()) is None
            result = await unit.commit()
    assert (result.outbox_id, result.results, result.outcome_writes) == (None, [], 0)


# -- release ---------------------------------------------------------------------------------------


async def test_a_release_applies_the_row_with_the_status_and_a_second_release_finds_nothing(
    marks: OutboxBed,
) -> None:
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    await outcome_mod.release_outcome_writes(turn, "delivered")
    assert await _rows(turn) == []
    assert await _note(marks) == {"m": {"note": "asked:delivered", "n": 1}}
    await outcome_mod.release_outcome_writes(turn, "read")
    assert await _note(marks) == {"m": {"note": "asked:delivered", "n": 1}}


async def test_a_released_row_is_an_ordinary_pending_save_carrying_the_status(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    dispatched: list[int] = []

    async def _held_back(_service: Any, row_id: int, **_kwargs: Any) -> None:
        dispatched.append(row_id)

    monkeypatch.setattr(outcome_mod, "dispatch_pending_save", _held_back)
    await outcome_mod.release_outcome_writes(turn, "provisional")
    [(row_id, status, landed, records, _calls)] = await _rows(turn)
    assert dispatched == [row_id]
    assert (status, landed) == ("pending", "provisional")
    assert records[0]["write"]["input"] == {"label": "asked", "status": "provisional"}
    # The sweep's apply (or any drain's) applies it as it applies any pending save.
    assert (await apply_row(marks.svc, row_id)).outcome == "applied"
    assert await _note(marks) == {"m": {"note": "asked:provisional", "n": 1}}


async def _held_an_hour(bed: OutboxBed, turn: str) -> None:
    """Hold a write on ``turn`` whose row was staged an hour ago."""
    await hold_on_outcome(bed, turn, mark_write(bed))
    await execute(
        "UPDATE state_outbox SET created_at = clock_timestamp() - interval '1 hour' WHERE turn_id = %s", (turn,)
    )


async def test_a_held_row_has_no_applicable_age(marks: OutboxBed) -> None:
    await _held_an_hour(marks, new_turn())
    statuses = {status: oldest for status, _rows, oldest in await marks.svc._store.outbox_status_counts()}
    assert statuses["awaiting_outcome"] is None


async def _released_after_an_hour(bed: OutboxBed, monkeypatch: pytest.MonkeyPatch) -> int:
    """A reply whose delivery took an hour: its row, held all that time, released and not yet applied."""
    turn = new_turn()
    await _held_an_hour(bed, turn)

    async def _held_back(_service: Any, row_id: int, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(outcome_mod, "dispatch_pending_save", _held_back)
    await outcome_mod.release_outcome_writes(turn, "delivered")
    [(row_id, status, _landed, _records, _calls)] = await _rows(turn)
    assert status == "pending"
    return row_id


async def test_a_released_rows_age_counts_from_its_release_and_its_creation_stays(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    row_id = await _released_after_an_hour(marks, monkeypatch)
    [(created_at, now)] = await execute(
        "SELECT created_at, clock_timestamp() FROM state_outbox WHERE id = %s", (row_id,)
    )
    assert (now - created_at).total_seconds() >= 3600
    statuses = {status: oldest for status, _rows, oldest in await marks.svc._store.outbox_status_counts()}
    assert (now - statuses["pending"]).total_seconds() < 60


async def test_a_released_rows_apply_latency_counts_from_its_release(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    row_id = await _released_after_an_hour(marks, monkeypatch)
    latencies: list[float] = []
    monkeypatch.setattr(outbox_metrics().apply_latency_seconds, "observe", latencies.append)
    assert (await apply_row(marks.svc, row_id)).outcome == "applied"
    assert len(latencies) == 1
    assert latencies[0] < 60


async def _calls_age(bed: OutboxBed) -> float:
    """Seconds since the oldest ``calls`` row became applicable, as the gauge reads it."""
    statuses = {status: oldest for status, _rows, oldest in await bed.svc._store.outbox_status_counts()}
    [(now,)] = await execute("SELECT clock_timestamp()", ())
    return (now - statuses["calls"]).total_seconds()


async def test_a_staged_calls_only_saves_age_counts_from_its_insert(marks: OutboxBed, probe: ProbeKind) -> None:
    row_id = await marks.enqueue(calls=(("nudge", {"x": 1}),))
    [(status,)] = await execute("SELECT status FROM state_outbox WHERE id = %s", (row_id,))
    assert status == "calls"
    assert await _calls_age(marks) < 60


async def test_a_released_calls_only_rows_age_counts_from_its_release(
    marks: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn = new_turn()
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.defer_call_on_outcome("nudge", {"x": 1})
            await unit.commit()
    await execute(
        "UPDATE state_outbox SET created_at = clock_timestamp() - interval '1 hour' WHERE turn_id = %s", (turn,)
    )

    async def _held_back(_service: Any, row_id: int, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(outcome_mod, "dispatch_pending_save", _held_back)
    await outcome_mod.release_outcome_writes(turn, "delivered")
    [(_id, status, _landed, _records, _calls)] = await _rows(turn)
    assert status == "calls"
    assert await _calls_age(marks) < 60


@pytest.mark.parametrize(("op_id", "applied"), [(None, 2), ("mine", 1)])
async def test_a_write_two_units_of_a_turn_hold_is_applied_once_per_unit_unless_its_author_keys_it(
    marks: OutboxBed, op_id: str | None, applied: int
) -> None:
    turn = new_turn()
    write = mark_write(marks).model_copy(update={"op_id": None if op_id is None else f"{op_id}-{turn}"})
    await hold_on_outcome(marks, turn, write)
    await hold_on_outcome(marks, turn, write)
    await outcome_mod.release_outcome_writes(turn, "delivered")
    assert await _rows(turn) == []
    assert await _note(marks) == {"m": {"note": "asked:delivered", "n": applied}}


async def test_a_younger_save_waits_behind_the_awaiting_row_and_applies_after_its_release(marks: OutboxBed) -> None:
    turn = new_turn()
    younger = await _younger_than(marks, hold_on_outcome(marks, turn, mark_write(marks)))
    [(awaiting, *_rest)] = await _rows(turn)
    assert awaiting < younger
    held = await apply_row(marks.svc, younger)
    assert (held.outcome, held.held_by) == ("awaiting", awaiting)
    assert await marks.status(younger) == "pending"
    await outcome_mod.release_outcome_writes(turn, "delivered")
    assert (await apply_row(marks.svc, younger)).outcome == "applied"
    # In key order: the mark first, then the younger save over it.
    assert await _note(marks) == {"m": {"note": "asked:delivered", "n": 1}, "n": 5}


async def test_a_read_through_an_alias_waits_for_the_held_write_on_its_canonical(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    await marks.enqueue(marks.write(marks.subject("p1"), [{"op": "set", "path": ["n"], "value": 1}]))
    await marks.enqueue(marks.write(marks.subject("p2"), [{"op": "set", "path": ["n"], "value": 2}]))
    await marks.svc.fold(
        marks.state, marks.subject("p2"), marks.subject("p1"), "merge", origin=WriteOrigin(consumer="c")
    )
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks, key="p1"))

    async def _held_back(*_args: Any, **_kwargs: Any) -> None:
        return None

    # Released to an ordinary pending save that nothing has applied yet.
    monkeypatch.setattr(outcome_mod, "dispatch_pending_save", _held_back)
    await outcome_mod.release_outcome_writes(turn, "delivered")
    expected = {"m": {"note": "asked:delivered", "n": 1}, "n": 1}
    assert await _note(marks, "p2") == expected
    assert await _note(marks, "p1") == expected


async def test_a_released_row_that_fails_to_apply_is_a_failed_row(marks: OutboxBed) -> None:
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    # The program the held write names is gone by the time the outcome lands.
    template = (await marks.svc.served_declaration(marks.state))["attachments"][0]["template"]
    await marks.svc.detach(marks.state, template)
    await outcome_mod.release_outcome_writes(turn, "delivered")
    [(_id, status, landed, _records, _calls)] = await _rows(turn)
    assert (status, landed) == ("failed", "delivered")
    assert await _stored(marks) == []


async def test_a_failed_release_is_counted_and_raised_and_the_row_stays_awaiting(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    failures = outbox_metrics().outcome_release_failures
    before = failures._value.get()

    async def _down(*_args: Any, **_kwargs: Any) -> None:
        raise ConnectionError("store down")

    monkeypatch.setattr(marks.svc._store, "outbox_mark_released", _down)
    with pytest.raises(ConnectionError):
        await outcome_mod.release_outcome_writes(turn, "delivered")
    assert failures._value.get() == before + 1
    [(_id, status, landed, _records, _calls)] = await _rows(turn)
    assert (status, landed) == ("awaiting_outcome", None)


# -- unmade and moved ------------------------------------------------------------------------------


async def test_finishing_unmade_deletes_the_awaiting_rows_counts_them_and_unblocks_the_key(marks: OutboxBed) -> None:
    turn = new_turn()

    async def _hold_two() -> None:
        await hold_on_outcome(marks, turn, mark_write(marks, "a"))
        await hold_on_outcome(marks, turn, mark_write(marks, "b"))

    younger = await _younger_than(marks, _hold_two())
    unmade = outbox_metrics().outcome_unmade
    before = unmade._value.get()
    assert await outcome_mod.finish_outcome_writes_unmade(turn) == 2
    assert unmade._value.get() == before + 2
    assert await _rows(turn) == []
    assert (await apply_row(marks.svc, younger)).outcome == "applied"
    assert await _note(marks) == {"n": 5}


async def test_finishing_unmade_leaves_a_released_row(marks: OutboxBed, monkeypatch: pytest.MonkeyPatch) -> None:
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))

    async def _held_back(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(outcome_mod, "dispatch_pending_save", _held_back)
    await outcome_mod.release_outcome_writes(turn, "delivered")
    assert await outcome_mod.finish_outcome_writes_unmade(turn) == 0
    assert [status for _id, status, *_rest in await _rows(turn)] == ["pending"]


async def test_a_rekey_moves_the_held_rows_to_the_resumers_turn_parked_and_widened(marks: OutboxBed) -> None:
    park, resumer = new_turn(), new_turn()
    await hold_on_outcome(marks, park, mark_write(marks, "b"))
    widened = '["tool","other","thread","t9"]'
    assert await outcome_mod.rekey_outcome_writes(park, resumer, [widened]) == 1
    assert await _rows(park) == []
    [(row_id, status, _landed, records, _calls)] = await _rows(resumer)
    assert status == "parked"
    assert records[0]["write"]["input"]["label"] == "b"
    [(subject_keys,)] = await execute("SELECT subject_keys FROM state_outbox WHERE id = %s", (row_id,))
    assert widened in subject_keys
    assert subject_key_of(marks.subject()) in subject_keys
    assert len(subject_keys) == len(set(subject_keys))


async def test_a_failed_rekey_is_counted_and_raised_and_the_rows_stay_with_the_park_turn(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    park, resumer = new_turn(), new_turn()
    await hold_on_outcome(marks, park, mark_write(marks))
    failures = outbox_metrics().outcome_release_failures
    before = failures._value.get()

    async def _down(*_args: Any, **_kwargs: Any) -> int:
        raise ConnectionError("store down")

    monkeypatch.setattr(marks.svc._store, "outbox_rekey", _down)
    with pytest.raises(ConnectionError):
        await outcome_mod.rekey_outcome_writes(park, resumer, [])
    assert failures._value.get() == before + 1
    [(_id, status, _landed, _records, _calls)] = await _rows(park)
    assert status == "awaiting_outcome"
    assert await _rows(resumer) == []


async def test_a_parked_turns_rows_moved_to_a_resumer_whose_reply_is_refused_are_finished_unmade(
    marks: OutboxBed,
) -> None:
    park, resumer = new_turn(), new_turn()
    await hold_on_outcome(marks, park, mark_write(marks, "asked"))
    assert await outcome_mod.rekey_outcome_writes(park, resumer, []) == 1
    now = time.time()
    refused = ConversationRecord(
        message_id=resumer,
        route_name="line",
        door="channel:twilio",
        thread_id=route_thread_id("line", "+15550002222"),
        client_address="+15550002222",
        our_identity="+15550001111",
        origin="client",
        inbound_text="yes",
        answer_status="error",
        answer="Sorry, something went wrong.",
        error="the reply could not be mapped",
        delivery_status=DeliveryStatus.DELIVERED,
        created_at=now,
        updated_at=now,
    )
    await settle_outcome_writes(refused)
    assert await _rows(park) == []
    assert await _rows(resumer) == []
    assert await _note(marks) is None


# -- calls held for the outcome --------------------------------------------------------------------


async def test_a_held_call_runs_with_the_status_after_the_release(marks: OutboxBed, probe: ProbeKind) -> None:
    turn = new_turn()
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.defer_call_on_outcome("nudge", {"x": 1})
            result = await unit.commit()
    assert (result.outbox_id, result.outcome_calls) == (None, 1)
    [(row_id, status, _landed, records, calls)] = await _rows(turn)
    assert (status, records) == ("awaiting_outcome", [])
    assert calls[0]["target"] == "nudge"
    await outcome_mod.release_outcome_writes(turn, "failed")
    [(_id, status, landed, _records, _calls)] = await _rows(turn)
    assert (status, landed) == ("calls", "failed")
    await run_calls(marks.svc, row_id)
    assert probe.applied == [({"target": "nudge", "arguments": {"x": 1, "status": "failed"}}, f"{row_id}:0")]
    assert await _rows(turn) == []


async def test_a_held_call_and_write_ride_one_row_and_the_call_runs_after_the_write(
    marks: OutboxBed, probe: ProbeKind
) -> None:
    turn = new_turn()
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.stage([], on_outcome=[mark_write(marks)])
            await unit.defer_call_on_outcome("nudge", {})
            await unit.commit()
    [(row_id, *_rest)] = await _rows(turn)
    await outcome_mod.release_outcome_writes(turn, "delivered")
    assert await _note(marks) == {"m": {"note": "asked:delivered", "n": 1}}
    await run_calls(marks.svc, row_id)
    assert probe.applied == [({"target": "nudge", "arguments": {"status": "delivered"}}, f"{row_id}:0")]


async def test_a_held_call_of_an_unmade_turn_never_runs(marks: OutboxBed, probe: ProbeKind) -> None:
    turn = new_turn()
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.defer_call_on_outcome("nudge", {})
            await unit.commit()
    assert await outcome_mod.finish_outcome_writes_unmade(turn) == 1
    assert await _rows(turn) == []
    assert probe.applied == []


async def test_a_failing_held_call_fails_the_row_and_the_next_entry_names_it(
    marks: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _notify(message: str, *, save_id: int, run_id: str | None) -> None:
        return None

    monkeypatch.setattr(loud_mod, "notify_failed_save", _notify)
    probe.raises = DeferredCallRefusedError("refused")
    turn = new_turn()
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.defer_call_on_outcome("nudge", {})
            await unit.commit()
    [(row_id, *_rest)] = await _rows(turn)
    await outcome_mod.release_outcome_writes(turn, "delivered")
    await run_calls(marks.svc, row_id)
    assert (await execute("SELECT status, failed_phase FROM state_outbox WHERE id = %s", (row_id,)))[0] == (
        "failed",
        "calls",
    )
    with on_turn(None, door="api:tools"), pytest.raises(StatePendingSaveFailedError) as raised:
        async with run_entry_drain():
            pytest.fail("the body must not run on a failed save")
    assert raised.value.extra == {"save_id": str(row_id)}


@pytest.mark.parametrize(
    ("door", "turn_id", "arguments", "match"),
    [
        ("api:tools", None, {}, r"needs a conversation turn.*door: api:tools, no turn\)"),
        ("channel:twilio", "turn-x", {"status": "sent"}, "must not carry 'status'"),
    ],
)
async def test_a_call_the_outcome_cannot_complete_is_refused(
    marks: OutboxBed, probe: ProbeKind, door: str, turn_id: str | None, arguments: dict[str, Any], match: str
) -> None:
    with on_turn(turn_id, door=door):
        async with marks.svc.open_unit() as unit:
            with pytest.raises(OutcomeWriteRefusedError, match=match):
                await unit.defer_call_on_outcome("nudge", arguments)
            await unit.discard()


# -- the operator door -----------------------------------------------------------------------------


async def test_the_operator_door_lists_and_discards_a_row_awaiting_its_outcome(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    notified: list[str] = []

    async def _notify(message: str, **_kwargs: Any) -> None:
        notified.append(message)

    from tai42_skeleton.states.service import pending_saves as pending_mod

    monkeypatch.setattr(pending_mod, "notify_failed_save", _notify)
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    [(row_id, *_rest)] = await _rows(turn)
    rows, counts = await marks.svc.list_pending_saves(status="awaiting_outcome", limit=500, before=None)
    assert row_id in [row.id for row in rows]
    assert {row.status for row in rows} == {"awaiting_outcome"}
    assert counts["awaiting_outcome"] >= 1
    got = await marks.svc.get_pending_save(row_id)
    assert got is not None
    assert got.turn_id == turn
    retried = await marks.svc.retry_pending_save(row_id)
    assert retried.requeued is False
    discarded = await marks.svc.discard_pending_save(row_id, principal="ops-key")
    assert discarded is not None
    assert discarded.id == row_id
    assert await _rows(turn) == []
    assert notified == [
        f"Pending state save {row_id} was discarded: what it had not applied is dropped, records already applied stay."
    ]


async def test_a_released_row_is_not_discarded(marks: OutboxBed, monkeypatch: pytest.MonkeyPatch) -> None:
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    [(row_id, *_rest)] = await _rows(turn)

    async def _held_back(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(outcome_mod, "dispatch_pending_save", _held_back)
    await outcome_mod.release_outcome_writes(turn, "delivered")
    rows, _counts = await marks.svc.list_pending_saves(status="awaiting_outcome", limit=500, before=None)
    assert row_id not in [row.id for row in rows]
    assert await marks.svc.discard_pending_save(row_id, principal=None) is None
