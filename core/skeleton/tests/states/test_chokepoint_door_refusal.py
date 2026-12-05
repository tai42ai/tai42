"""The state chokepoint refuses a write under no door context, and one under a door the registry does not hold.

Each refusal comes before anything is stamped or written: the write's code path bypassed its door.
A write under a declared door is stamped with that door. Driven against the faithful in-memory
Postgres so the real service and store run.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.doors import DoorDeclaration, MissingDoorContextError, UndeclaredDoorError
from tai42_contract.states import StateContext
from tai42_contract.states.models import StateBatchWrite, StateDeclaration, StateSubject, WriteOrigin
from tests._held_door import held_door

from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.service import StatesService

from .conftest import FakeStatesPg

_PROBE_DOOR = "probe-writer"
_ORIGIN = WriteOrigin(consumer="run")
_DECLARATION = StateDeclaration(
    name="notes",
    schema={"type": "object", "properties": {"n": {"type": "integer"}}},
    subject_kinds=["thread"],
    default_subject_kind="thread",
)
_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
_OPS = [{"op": "set", "path": ["n"], "value": 1}]


@pytest.fixture(autouse=True)
def _probe_door() -> Iterator[None]:
    """A declared door for the stamped write, held in the committed generation for the test alone."""
    with held_door(DoorDeclaration(name=_PROBE_DOOR, identity="caller", thread="none", owner="probe.writer")):
        yield


def _context(door: str) -> StateContext:
    return StateContext(door=door, candidates=None, thread=None, actor="alice")


def test_completing_an_origin_under_no_context_is_refused(pg_svc: StatesService) -> None:
    with pytest.raises(MissingDoorContextError):
        pg_svc._complete_origin(_ORIGIN)  # pyright: ignore[reportPrivateUsage]


def test_completing_an_origin_under_an_undeclared_door_is_refused(pg_svc: StatesService) -> None:
    with state_context(_context("probe-undeclared")), pytest.raises(UndeclaredDoorError):
        pg_svc._complete_origin(_ORIGIN)  # pyright: ignore[reportPrivateUsage]


def test_completing_an_origin_under_a_declared_door_stamps_it(pg_svc: StatesService) -> None:
    with state_context(_context(_PROBE_DOOR)):
        completed = pg_svc._complete_origin(_ORIGIN)  # pyright: ignore[reportPrivateUsage]
    assert (completed.door, completed.actor, completed.consumer) == (_PROBE_DOOR, "alice", "run")


async def test_a_write_under_no_context_lands_nothing(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    await pg_svc.put_declaration(_DECLARATION)
    with pytest.raises(MissingDoorContextError):
        await pg_svc.apply("notes", _SUBJECT, _OPS, op_id=None, origin=_ORIGIN)
    assert not states_pg.records
    assert not states_pg.writes
    assert not states_pg.outbox


async def test_a_write_under_an_undeclared_door_lands_nothing(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    await pg_svc.put_declaration(_DECLARATION)
    with state_context(_context("probe-undeclared")), pytest.raises(UndeclaredDoorError):
        await pg_svc.apply("notes", _SUBJECT, _OPS, op_id=None, origin=_ORIGIN)
    assert not states_pg.records
    assert not states_pg.writes
    assert not states_pg.outbox


async def test_a_staged_write_under_no_context_is_refused_and_commits_nothing(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    await pg_svc.put_declaration(_DECLARATION)
    async with pg_svc.open_unit() as unit:
        with pytest.raises(MissingDoorContextError):
            await unit.stage([StateBatchWrite(state="notes", subject=_SUBJECT, ops=_OPS, origin=_ORIGIN)])
        await unit.discard()
    assert not states_pg.records
    assert not states_pg.writes
    assert not states_pg.outbox


async def test_a_write_under_a_declared_door_lands_stamped(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    await pg_svc.put_declaration(_DECLARATION)
    with state_context(_context(_PROBE_DOOR)):
        result = await pg_svc.apply("notes", _SUBJECT, _OPS, op_id=None, origin=_ORIGIN)
    assert result.applied is True
    view = await pg_svc.read("notes", _SUBJECT)
    assert view is not None
    assert view.data == {"n": 1}
    assert [(write["door"], write["actor"]) for write in states_pg.writes] == [(_PROBE_DOOR, "alice")]
