"""A pending save names states that stand, on a real database.

The commit that writes a save holds the declaration of every state it names, and is refused where one is gone. A
state's delete takes its part of every save, so nothing of a save reaches a state made anew under the name.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from time import monotonic
from typing import Any

import pytest
from tai42_contract.ownership import HeldNameGoneError
from tai42_contract.states import AttachBody, StateUnit
from tai42_contract.states.errors import DeclarationInUseError
from tai42_contract.states.models import StateDeclaration, StateSubject
from tai42_contract.states.ownership import StateOwnership
from tai42_kit.time_testing import park_until, poll_until, wait_reached

from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.states.db import STATES_COMPONENT
from tai42_skeleton.states.outbox import outcome as outcome_mod
from tai42_skeleton.states.outbox.apply import apply_row
from tai42_skeleton.states.outbox.drain import drain_subjects
from tai42_skeleton.states.outbox.keys import subject_key_of

from ..._fakes.caller_identity import deployment_caller
from ..._held_door import held_door
from ..._store_sql import a_statement_waits_on_a_lock
from ...conversations.conftest import (
    EchoTool,
    FakeChannel,
    FakeManager,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    serve_tool,
)
from ...conversations.session_delivery import SENDER
from ..conftest import REAL_POSTGRES_FIXTURES, ProbeKind
from .conftest import _TURN_DOOR, SCHEMA, OutboxBed, execute, mark_write, new_turn, on_turn

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]

_SET = [{"op": "set", "path": ["n"], "value": 1}]


def _declared(name: str) -> StateDeclaration:
    return StateDeclaration(name=name, schema=SCHEMA, subject_kinds=["thread"], default_subject_kind="thread")


@pytest.fixture
async def second(bed: OutboxBed) -> AsyncIterator[str]:
    """A state beside the bed's."""
    name = f"st_{uuid.uuid4().hex[:12]}"
    with deployment_caller():
        await bed.svc.put_declaration(_declared(name))
    yield name
    await bed.svc._store.remove_declarations([name])


async def _delete(bed: OutboxBed, name: str) -> None:
    with deployment_caller():
        await bed.svc.delete_declaration(name)


async def _remove(bed: OutboxBed, name: str) -> None:
    await bed.svc._store.remove_declarations([name])


async def _stage(bed: OutboxBed, unit: StateUnit) -> None:
    await unit.stage([bed.write(bed.subject(), _SET)])


async def _hold(bed: OutboxBed, unit: StateUnit) -> None:
    await unit.stage([], on_outcome=[mark_write(bed)])


async def _commit(bed: OutboxBed, unit: StateUnit) -> None:
    await unit.commit()


async def _save_staged(bed: OutboxBed, unit: StateUnit) -> None:
    await bed.svc.save_staged()


_Step = Callable[[OutboxBed, StateUnit], Awaitable[None]]


@pytest.mark.parametrize("end", [_delete, _remove], ids=["delete", "removal"])
@pytest.mark.parametrize(
    ("stage", "write"),
    [(_stage, _commit), (_stage, _save_staged), (_hold, _commit)],
    ids=["commit", "save-before-commit", "held-for-the-reply"],
)
async def test_a_save_written_after_its_state_s_delete_is_refused_and_holds_nothing(
    marks: OutboxBed, end: Callable[[OutboxBed, str], Awaitable[None]], stage: _Step, write: _Step
) -> None:
    with on_turn(new_turn()):
        async with marks.svc.open_unit() as unit:
            await stage(marks, unit)
            await end(marks, marks.state)
            with pytest.raises(HeldNameGoneError) as refused:
                await write(marks, unit)

    assert str(refused.value) == f"state {marks.state} does not exist (deleted)"
    assert await execute("SELECT id FROM state_outbox WHERE states @> ARRAY[%s]::text[]", (marks.state,)) == []
    await drain_subjects(marks.svc, [subject_key_of(marks.subject())], deadline=monotonic() + 5)


async def test_a_save_of_a_standing_state_and_a_deleted_one_is_refused_whole(bed: OutboxBed, second: str) -> None:
    write = bed.write(bed.subject(), _SET)
    async with bed.svc.open_unit() as unit:
        await unit.stage([write, write.model_copy(update={"state": second})])
        await _delete(bed, second)
        with pytest.raises(HeldNameGoneError, match=second):
            await unit.commit()

    assert await bed.svc.read(bed.state, bed.subject()) is None


@pytest.mark.parametrize("end", ["delete", "removal"])
async def test_a_state_s_delete_waits_for_an_open_commit_and_meets_its_save(bed: OutboxBed, end: str) -> None:
    store = bed.svc._store
    written, release = asyncio.Event(), asyncio.Event()

    async def _commit_held_open() -> None:
        async with store.begin() as conn:
            await store.outbox_insert(
                record_keys=[],
                subject_keys=[],
                targets=[],
                states=[bed.state],
                run_id=bed.state,
                trace_id=None,
                parent_span_id=None,
                records=[],
                subjects=[],
                calls=[],
                turn_id=None,
                admit_persons_in_txn=bed.svc._refuse_erasing_persons,
                conn=conn,
            )
            await conn.execute(
                "UPDATE state_outbox SET status = 'pending', records_applied_at = NULL WHERE run_id = %s", (bed.state,)
            )
            written.set()
            await park_until(release)

    committing = asyncio.create_task(_commit_held_open())
    await wait_reached(written, "the save's insert")
    act: asyncio.Task[Any] = asyncio.create_task(
        store.delete_declaration(bed.state) if end == "delete" else store.remove_declarations([bed.state])
    )
    await poll_until(lambda: a_statement_waits_on_a_lock(component=STATES_COMPONENT))
    assert not act.done()
    release.set()
    await committing

    of_the_state = "SELECT states FROM state_outbox WHERE run_id = %s"
    if end == "delete":
        with pytest.raises(DeclarationInUseError):
            await act
        assert await execute(of_the_state, (bed.state,)) == [([bed.state],)]
    else:
        await act
        assert await execute(of_the_state, (bed.state,)) == []


async def test_a_deleted_state_s_part_of_a_parked_turn_goes_with_it_and_lands_in_no_state_made_anew(
    marks: OutboxBed, second: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outcome_mod, "dispatch_pending_save", _dispatch_nothing)
    [(template,)] = await execute("SELECT template FROM state_attachments WHERE state = %s", (marks.state,))
    await marks.svc.attach(second, template, AttachBody(path=["m"]))
    turn, held = new_turn(), mark_write(marks, key="t2")
    with on_turn(turn):
        async with marks.svc.open_unit() as unit:
            await unit.stage([], on_outcome=[held.model_copy(update={"state": second}), held])
            await unit.commit()
    assert await outcome_mod.park_outcome_writes(turn) == 1

    await _remove(marks, second)
    with deployment_caller():
        await marks.svc.put_declaration(_declared(second))
        await marks.svc.attach(second, template, AttachBody(path=["m"]))
    await marks.svc._store.write_declaration_ownership(second, StateOwnership(owner="b"))
    assert await outcome_mod.rearm_outcome_writes(turn) == 1
    await outcome_mod.release_outcome_writes(turn, "delivered")

    [(row_id, states)] = await execute("SELECT id, states FROM state_outbox WHERE turn_id = %s", (turn,))
    assert states == [marks.state]
    assert (await apply_row(marks.svc, row_id)).outcome == "applied"
    records = await execute(
        "SELECT state, subject_key, data FROM state_records WHERE state = ANY(%s)", ([marks.state, second],)
    )
    assert records == [(marks.state, "t2", {"m": {"note": "asked:delivered", "n": 1}})]
    await drain_subjects(marks.svc, [subject_key_of(marks.subject("t2"))], deadline=monotonic() + 5)


async def _dispatch_nothing(*_args: Any, **_kwargs: Any) -> None:
    """Leave a released save to the test's own apply."""


async def test_a_state_s_delete_leaves_the_saves_that_never_wrote_a_state(
    bed: OutboxBed, second: str, probe: ProbeKind
) -> None:
    failed = await bed.enqueue(calls=(("echo", {}),))
    await bed.fail(failed)
    held = await bed.enqueue(calls=(("echo", {}),))
    await execute("UPDATE state_outbox SET status = 'parked', records_applied_at = NULL WHERE id = %s", (held,))

    await _remove(bed, second)

    assert (await bed.status(failed), await bed.status(held)) == ("failed", "parked")


class _WritingTool(EchoTool):
    """A tool whose first run writes the thread's record of ``state``, which is deleted before the run's commit."""

    def __init__(self, bed: OutboxBed) -> None:
        super().__init__(reply="noted")
        self._bed = bed

    async def answer(self, message: str) -> str:
        if len(self.calls) == 1:
            context = current_state_context()
            assert context is not None
            subjects = context.addressed_subjects()
            assert subjects is not None
            subject = StateSubject(
                target_kind=subjects.target_kind,
                target_name=subjects.target_name,
                kind="thread",
                key=subjects.by_kind["thread"],
            )
            async with self._bed.svc.open_unit() as unit:
                await unit.stage([self._bed.write(subject, _SET)])
                await _remove(self._bed, self._bed.state)
                await unit.commit()
        return await super().answer(message)


async def test_a_message_whose_run_s_state_was_deleted_fails_alone_and_the_thread_s_next_one_is_answered(
    bed: OutboxBed, conversations_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = FakeChannel()
    conversations_env.seed_route("tool-line")
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    serve_tool(monkeypatch, _WritingTool(bed))
    records: list[ConversationRecord] = []
    for text in ("first", "second"):
        with held_door(_TURN_DOOR):
            message_id = await intake_module.accept(
                "twilio",
                "+15550001111",
                SENDER,
                SENDER,
                text,
                f"provider-{text}",
                medium_message_id=None,
                reply_to_medium_message_id=None,
            )
            await _settle()
        record = await _store().get_record(message_id)
        assert record is not None
        records.append(record)

    assert [record.answer_status for record in records] == ["error", "answered"]
    assert records[0].error == f"turn error: state {bed.state} does not exist (deleted)"
    assert channel.sends[-1].message == "noted"
