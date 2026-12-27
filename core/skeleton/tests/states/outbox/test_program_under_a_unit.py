"""A counting program staged on a unit, on a real database: a run of it elsewhere that lands before any of the unit's
reads of the record is counted, before and after a save of the unit."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.states.models import StateContext, WriteOrigin

from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.outbox.apply import apply_row
from tai42_skeleton.states.service.unit import current_state_unit

from ..conftest import REAL_POSTGRES_FIXTURES
from .conftest import OutboxBed, execute

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]

_ORIGIN = WriteOrigin(consumer="c", run_id="run-1")

_INPUT = {"label": "x", "status": "s"}


async def _count(bed: OutboxBed) -> None:
    await bed.svc.apply_template_jq(bed.state, bed.subject(), "mark", _INPUT, op_id=None, origin=_ORIGIN)


async def _count_elsewhere(bed: OutboxBed) -> None:
    """One run of the program from a root of execution of its own, which holds no unit: written at once."""

    async def _entered() -> None:
        with state_context(StateContext(door=API_TOOLS_DOOR.name, candidates=None, thread=None)):
            await _count(bed)

    await spawn_root_task(_entered())


def _count_elsewhere_before_read(bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, nth: int) -> None:
    """Land one run elsewhere just before the unit's ``nth`` read of a record from the store."""
    read = bed.svc._store.read_record_view
    reads = 0

    async def _read(*args: Any, **kwargs: Any) -> Any:
        nonlocal reads
        if current_state_unit() is not None and kwargs.get("conn") is None:
            reads += 1
            if reads == nth:
                await _count_elsewhere(bed)
        return await read(*args, **kwargs)

    monkeypatch.setattr(bed.svc._store, "read_record_view", _read)


async def _counted(bed: OutboxBed) -> int:
    record = await bed.svc.read(bed.state, bed.subject())
    assert record is not None
    return record.data["m"]["n"]


@pytest.mark.parametrize("nth", [1, 2])
async def test_a_run_elsewhere_before_any_read_of_the_unit_is_counted(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch, nth: int
) -> None:
    _count_elsewhere_before_read(marks, monkeypatch, nth)
    async with marks.svc.open_unit() as unit:
        await _count(marks)
        committed = int((await unit.commit()).outbox_id or 0)

    assert (await apply_row(marks.svc, committed)).outcome == "applied"
    assert await _counted(marks) == 2


@pytest.mark.parametrize("nth", [1, 2])
async def test_a_run_elsewhere_before_any_read_after_a_save_is_counted(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch, nth: int
) -> None:
    async with marks.svc.open_unit() as unit:
        await _count(marks)
        saved = int((await marks.svc.save_staged()).outbox_id or 0)
        assert (await apply_row(marks.svc, saved)).outcome == "applied"
        _count_elsewhere_before_read(marks, monkeypatch, nth)
        await _count(marks)
        committed = int((await unit.commit()).outbox_id or 0)

    assert (await apply_row(marks.svc, committed)).outcome == "applied"
    assert await _counted(marks) == 3


@pytest.mark.parametrize("staged", [False, True])
async def test_a_repeated_op_id_does_not_run_its_program(marks: OutboxBed, staged: bool) -> None:
    op_id = f"once:{marks.state}"

    async def _mark(input_: Any) -> bool:
        result = await marks.svc.apply_template_jq(
            marks.state, marks.subject(), "mark", input_, op_id=op_id, origin=_ORIGIN
        )
        return result.applied

    try:
        assert await _mark(_INPUT) is True
        # An input the program refuses: a repeat answers before the program is run.
        if staged:
            async with marks.svc.open_unit() as unit:
                assert await _mark({}) is False
                await unit.discard()
        else:
            assert await _mark({}) is False
        assert await _counted(marks) == 1
    finally:
        await execute("DELETE FROM state_applied_ops WHERE op_id = %s", (op_id,))
