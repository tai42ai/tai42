"""A pending save on real Postgres: its writes and calls read back as they were staged, and refused text is refused
at the save."""

from __future__ import annotations

import json
from typing import Any, LiteralString
from unittest.mock import AsyncMock

import pytest

from tai42_skeleton.states.outbox import outcome as outcome_mod
from tai42_skeleton.states.outbox.apply import apply_row
from tai42_skeleton.states.outbox.models import OutboxRow

from ..._refused_text import each_refused_text
from ..._written_order import DOCUMENT, FORM, written
from ..conftest import REAL_POSTGRES_FIXTURES, ProbeKind
from .conftest import OutboxBed, execute, mark_write, new_turn, on_turn

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]


async def _row(bed: OutboxBed, row_id: int) -> OutboxRow:
    row = await bed.svc._store.outbox_row(row_id)
    assert row is not None
    return row


def _set(field: str, value: Any) -> dict[str, Any]:
    return {"op": "set", "path": [field], "value": value}


async def test_a_staged_record_and_a_deferred_call_read_back_and_land_as_written(
    bed: OutboxBed, probe: ProbeKind
) -> None:
    write = bed.write(bed.subject(), [_set("schema", FORM), _set("note", "kept")])
    row_id = await bed.enqueue(write, calls=(("echo", DOCUMENT),))
    row = await _row(bed, row_id)
    [item], [subject], [call] = row.records, row.subjects, row.calls
    assert item.write is not None
    assert item.write.ops is not None
    assert written(item.write.ops[0]["value"]) == written(FORM)
    assert written(subject.projected) == written(DOCUMENT)
    assert written(call.payload["arguments"]) == written(DOCUMENT)

    await apply_row(bed.svc, row_id)
    record = await bed.svc.read(bed.state, bed.subject())
    assert record is not None
    assert written(record.data) == written(DOCUMENT)


async def test_a_write_and_a_call_held_for_a_reply_read_back_as_written_before_and_after_its_outcome(
    marks: OutboxBed, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outcome_mod, "dispatch_pending_save", AsyncMock())
    turn = new_turn()
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.stage([], on_outcome=[mark_write(marks, input_={"label": DOCUMENT})])
            await unit.defer_call_on_outcome("echo", DOCUMENT)
            await unit.commit()
    [(row_id,)] = await execute("SELECT id FROM state_outbox WHERE turn_id = %s", (turn,))

    async def held() -> list[str]:
        [item], [call] = (row := await _row(marks, row_id)).records, row.calls
        assert item.write is not None
        assert isinstance(item.write.input, dict)
        # The release hands the reply's status into the call's arguments.
        arguments = {member: value for member, value in call.payload["arguments"].items() if member != "status"}
        return [written(item.write.input["label"]), written(arguments)]

    assert await held() == [written(DOCUMENT), written(DOCUMENT)]
    await outcome_mod.release_outcome_writes(turn, "delivered")
    assert (await _row(marks, row_id)).status == "pending"
    assert await held() == [written(DOCUMENT), written(DOCUMENT)]


@each_refused_text
async def test_a_staged_record_whose_text_is_refused_raises_at_the_save(
    bed: OutboxBed, text: str, refusal: type[Exception]
) -> None:
    with pytest.raises(refusal):
        await bed.enqueue(bed.write(bed.subject(), [_set("note", text)]))


@each_refused_text
async def test_a_deferred_call_whose_text_is_refused_raises_at_the_save(
    bed: OutboxBed, probe: ProbeKind, text: str, refusal: type[Exception]
) -> None:
    with pytest.raises(refusal):
        await bed.enqueue(calls=(("echo", {"note": text}),))


@pytest.mark.parametrize(
    "update",
    [
        pytest.param("UPDATE state_outbox SET records = %s::json WHERE id = %s", id="records"),
        pytest.param("UPDATE state_outbox SET subjects = %s::json WHERE id = %s", id="subjects"),
        pytest.param("UPDATE state_outbox SET calls = %s::json WHERE id = %s", id="calls"),
    ],
)
@each_refused_text
async def test_each_document_of_a_pending_save_refuses_the_text_by_itself(
    bed: OutboxBed, update: LiteralString, text: str, refusal: type[Exception]
) -> None:
    row_id = await bed.enqueue(bed.write(bed.subject(), [_set("note", "kept")]))
    with pytest.raises(refusal):
        await execute(update, (json.dumps([text]), row_id))
