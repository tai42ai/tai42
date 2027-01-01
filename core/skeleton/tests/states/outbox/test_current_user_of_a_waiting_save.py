"""The account ``$current_user`` reads in an update program a waiting save runs, on a REAL Postgres.

It is the one its run acted as when it wrote, whoever applies the save: its own task, which acts as nobody, or the read
of another account.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from typing import Any

import pytest
from tai42_contract.states import AttachBody, StateTemplateDocument
from tai42_contract.states.models import StateBatchWrite, WriteOrigin

from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.states.outbox import outcome as outcome_mod
from tai42_skeleton.states.outbox.apply import apply_row
from tai42_skeleton.states.outbox.tasks import in_flight_tasks

from ..._fakes.caller_identity import deployment_caller
from ..conftest import REAL_POSTGRES_FIXTURES
from .conftest import OutboxBed, execute, hold_on_outcome, new_turn

pytestmark = [pytest.mark.integration, REAL_POSTGRES_FIXTURES]

_STAMPS = '[{op: "set", path: ["by"], value: ((.by // []) + [$current_user])}]'


def _account(name: str) -> CallerIdentity:
    return CallerIdentity(user_id=name, principal=name, key_fingerprint="")


@pytest.fixture
async def stamped(marks: OutboxBed) -> AsyncIterator[OutboxBed]:
    """The bed's state with two update programs that add ``$current_user`` to ``by``: ``stamp``, and ``stamp_outcome``
    for a write held for the reply's outcome."""
    template = f"tp-{uuid.uuid4().hex[:12]}"
    program = {"purpose": "update", "writes": [["by"]], "jq": {"content": _STAMPS}}
    with deployment_caller():
        await marks.svc.put_template(
            StateTemplateDocument.model_validate(
                {
                    "name": template,
                    "schema": {"type": "object", "properties": {"by": {"type": "array"}}},
                    "template_jq": {
                        "stamp": {**program, "params": ["label"]},
                        "stamp_outcome": {**program, "params": ["label", "status"]},
                    },
                }
            ),
            replace=False,
        )
    await marks.svc.attach(marks.state, template, AttachBody(path=["s"]))
    yield marks
    await execute("DELETE FROM state_attachments WHERE state = %s", (marks.state,))
    await execute("DELETE FROM state_templates WHERE name = %s", (template,))


def _write(bed: OutboxBed, program: str) -> StateBatchWrite:
    return StateBatchWrite(
        state=bed.state,
        subject=bed.subject("t1"),
        template_jq=program,
        input={"label": "x"},
        origin=WriteOrigin(consumer="c", run_id="run-1"),
    )


async def _stored_by(bed: OutboxBed) -> list[str | None]:
    ((document,),) = await execute(
        "SELECT data FROM state_records WHERE state = %s AND subject_key = %s", (bed.state, "t1")
    )
    return document["s"]["by"]


async def _alice_s_write_held_and_released(bed: OutboxBed) -> None:
    turn = new_turn()
    with execution_identity_scope(_account("alice")):
        await hold_on_outcome(bed, turn, _write(bed, "stamp_outcome"))
    await outcome_mod.release_outcome_writes(turn, "delivered")


async def test_a_write_held_for_the_outcome_stores_its_run_s_account_when_its_own_task_applies_it(
    stamped: OutboxBed,
) -> None:
    await _alice_s_write_held_and_released(stamped)
    await asyncio.gather(*in_flight_tasks())
    assert await _stored_by(stamped) == ["alice"]


async def test_a_write_held_for_the_outcome_stores_its_run_s_account_when_another_account_s_read_applies_it(
    stamped: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def lost(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(outcome_mod, "dispatch_pending_save", lost)
    await _alice_s_write_held_and_released(stamped)
    with execution_identity_scope(_account("bob")):
        await stamped.svc.read(stamped.state, stamped.subject("t1"))
    assert await _stored_by(stamped) == ["alice"]


async def test_a_write_held_by_a_run_of_no_account_stores_null_when_an_account_s_read_applies_it(
    stamped: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def lost(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(outcome_mod, "dispatch_pending_save", lost)
    turn = new_turn()
    await hold_on_outcome(stamped, turn, _write(stamped, "stamp_outcome"))
    await outcome_mod.release_outcome_writes(turn, "delivered")
    with execution_identity_scope(_account("bob")):
        await stamped.svc.read(stamped.state, stamped.subject("t1"))
    assert await _stored_by(stamped) == [None]


async def _two_accounts_write_at_once(bed: OutboxBed) -> list[int]:
    """Alice's and Bob's saves, both staged over the same record before either commits; their ids."""
    async with AsyncExitStack() as stack:
        units = []
        for name in ("alice", "bob"):
            with execution_identity_scope(_account(name)):
                unit = await stack.enter_async_context(bed.svc.open_unit())
                await unit.stage([_write(bed, "stamp")])
                units.append(unit)
        return [int((await unit.commit()).outbox_id or 0) for unit in units]


async def test_a_program_run_again_over_a_moved_record_stores_its_own_run_s_account(stamped: OutboxBed) -> None:
    for row in await _two_accounts_write_at_once(stamped):
        await spawn_root_task(apply_row(stamped.svc, row))
    assert await _stored_by(stamped) == ["alice", "bob"]


async def test_a_program_run_again_in_a_third_account_s_read_stores_its_own_run_s_account(stamped: OutboxBed) -> None:
    await _two_accounts_write_at_once(stamped)
    with execution_identity_scope(_account("carol")):
        await stamped.svc.read(stamped.state, stamped.subject("t1"))
    assert await _stored_by(stamped) == ["alice", "bob"]
