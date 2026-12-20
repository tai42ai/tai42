"""The key that records a state binding's update set and the save that carries the set, on a real database.

The save's dispatch is held back, so a set is applied again while its save still waits.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.states import StateBinding, StateUpdate
from tai42_contract.states.models import StateDeclaration
from tai42_contract.template import TemplatedText

from tai42_skeleton.states.outbox.apply import apply_row
from tai42_skeleton.tools.state_binding import apply_binding_updates

from .._update_sets import (
    RECORD_SCHEMA,
    close_then_reopen,
    closing,
    fail_next_insert,
    fail_next_transaction_at_its_end,
    updates_of,
)
from ..conftest import REAL_POSTGRES_FIXTURES
from ..fake_service_store import binding_app
from .conftest import OutboxBed, execute, new_turn, on_turn

pytestmark = [pytest.mark.integration, REAL_POSTGRES_FIXTURES]


@pytest.fixture
async def scope() -> AsyncIterator[str]:
    """A run's scope no other test applies under; its ledger rows go with the test."""
    scope = f"run-{uuid.uuid4().hex[:12]}"
    yield scope
    await execute("DELETE FROM state_applied_ops WHERE op_id LIKE %s", (f"%{scope}%",))


@pytest.fixture
async def closable(bed: OutboxBed) -> OutboxBed:
    """The bed, its record one the closing bindings write."""
    await bed.svc.put_declaration(
        StateDeclaration(name=bed.state, schema=RECORD_SCHEMA, subject_kinds=["thread"], default_subject_kind="thread")
    )
    return bed


async def _apply(bed: OutboxBed, binding: StateBinding, scope: str) -> None:
    await apply_binding_updates(binding_app(bed.svc), binding, {}, "done", "door-1", idempotency_scope=scope)


async def _saves(bed: OutboxBed) -> list[str]:
    """The status of every save on the bed's state, oldest first."""
    rows = await execute("SELECT status FROM state_outbox WHERE states @> ARRAY[%s]::text[] ORDER BY id", (bed.state,))
    return [row[0] for row in rows]


async def _keys(scope: str) -> int:
    rows = await execute("SELECT count(*) FROM state_applied_ops WHERE op_id LIKE %s", (f"%{scope}%",))
    return rows[0][0]


async def _applied(bed: OutboxBed) -> dict[str, Any] | None:
    """The bed's record once every save held back is applied."""
    for row_id, _records, _calls in bed.held:
        await apply_row(bed.svc, row_id)
    record = await bed.svc.read(bed.state, bed.subject())
    return None if record is None else record.data


async def test_a_set_is_recorded_with_its_save_before_the_save_applies(closable: OutboxBed, scope: str) -> None:
    await _apply(closable, closing(closable.state), scope)
    assert (await _saves(closable), await _keys(scope)) == (["pending"], 1)

    await _apply(closable, closing(closable.state), scope)

    assert await _saves(closable) == ["pending"]
    assert await _applied(closable) == {"closed": True}


async def test_an_update_that_wrote_nothing_writes_nothing_after_its_sibling_applied(
    closable: OutboxBed, scope: str
) -> None:
    await _apply(closable, close_then_reopen(closable.state), scope)
    assert await _applied(closable) == {"closed": True}

    await _apply(closable, close_then_reopen(closable.state), scope)

    assert await _applied(closable) == {"closed": True}


async def test_a_refused_save_leaves_no_key_and_the_set_is_written_next(
    closable: OutboxBed, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fail_next_insert(closable.svc, monkeypatch)
    with pytest.raises(ConnectionError, match="refused"):
        await _apply(closable, closing(closable.state), scope)
    assert (await _saves(closable), await _keys(scope)) == ([], 0)

    await _apply(closable, closing(closable.state), scope)
    assert (await _saves(closable), await _keys(scope)) == (["pending"], 1)
    assert await _applied(closable) == {"closed": True}


async def test_a_transaction_lost_before_its_commit_leaves_neither_save_nor_key(
    closable: OutboxBed, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fail_next_transaction_at_its_end(closable.svc, monkeypatch)
    with pytest.raises(ConnectionError, match="lost before the commit"):
        await _apply(closable, closing(closable.state), scope)
    assert (await _saves(closable), await _keys(scope)) == ([], 0)

    await _apply(closable, closing(closable.state), scope)
    assert (await _saves(closable), await _keys(scope)) == (["pending"], 1)


async def test_a_set_staged_in_a_discarded_unit_leaves_no_key(closable: OutboxBed, scope: str) -> None:
    async with closable.svc.open_unit() as unit:
        await _apply(closable, closing(closable.state), scope)
        await unit.discard()
    assert (await _saves(closable), await _keys(scope)) == ([], 0)

    await _apply(closable, closing(closable.state), scope)
    assert (await _saves(closable), await _keys(scope)) == (["pending"], 1)


async def test_a_set_held_whole_for_the_reply_is_held_once(marks: OutboxBed, scope: str) -> None:
    held = updates_of(
        marks.state, StateUpdate(template_jq="mark", adapter=TemplatedText(content='{label: "asked"}'), on="outcome")
    )
    with on_turn(new_turn()):
        await _apply(marks, held, scope)
        assert (await _saves(marks), await _keys(scope)) == (["awaiting_outcome"], 1)
        await _apply(marks, held, scope)

    assert await _saves(marks) == ["awaiting_outcome"]


async def test_two_evaluations_at_one_moment_write_the_set_once(closable: OutboxBed, scope: str) -> None:
    staged = asyncio.Barrier(2)

    async def evaluated_beside_the_other() -> None:
        async with closable.svc.open_unit() as unit:
            await _apply(closable, closing(closable.state), scope)
            await staged.wait()
            await unit.commit()

    async with asyncio.timeout(30), asyncio.TaskGroup() as both:
        both.create_task(evaluated_beside_the_other())
        both.create_task(evaluated_beside_the_other())

    assert await _applied(closable) == {"closed": True}
    writes = await execute("SELECT count(*) FROM state_writes WHERE state = %s", (closable.state,))
    assert writes[0][0] == 1
