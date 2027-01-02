"""A unit of work saved before its commit: the save's place in its subjects' order, what the unit serves after it, and
the end a failed save puts to the unit; and one unit staged on by several tasks at once."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.states.errors import ValueValidationError
from tai42_contract.states.models import (
    ApplyResult,
    AttachBody,
    StateBatchWrite,
    StateContext,
    StateDeclaration,
    StateSubject,
    StateTemplateDocument,
    WriteOrigin,
)
from tai42_contract.states.unit import StateUnitClosedError, StateUnitSaveFailedError
from tai42_kit.time_testing import park_until, wait_reached

from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.outbox import enqueue as enqueue_mod
from tai42_skeleton.states.service.service import StatesService

from .conftest import FakeStatesPg, ProbeKind

pytestmark = pytest.mark.usefixtures("door_context")

_ORIGIN = WriteOrigin(consumer="run")

_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}, "note": {"type": "string"}}}


def _subject(key: str = "t1") -> StateSubject:
    return StateSubject(target_kind="agent", target_name="a", kind="thread", key=key)


def _set(field: str, value: object, *, key: str = "t1", op_id: str | None = None) -> StateBatchWrite:
    ops = [{"op": "set", "path": [field], "value": value}]
    return StateBatchWrite(state="notes", subject=_subject(key), ops=ops, op_id=op_id, origin=_ORIGIN)


def _stored(states_pg: FakeStatesPg, key: str = "t1") -> dict[str, Any] | None:
    row = states_pg.records.get(("notes", "agent", "a", "thread", key))
    return None if row is None else row["data"]


@pytest.fixture
async def svc(pg_svc: StatesService) -> StatesService:
    """The states service with the state ``notes`` declared."""
    await pg_svc.put_declaration(
        StateDeclaration(name="notes", schema=_SCHEMA, subject_kinds=["thread"], default_subject_kind="thread")
    )
    return pg_svc


@pytest.fixture
def dispatched(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, bool, bool]]:
    """Each save's dispatch, recorded in place of being applied."""
    held: list[tuple[int, bool, bool]] = []

    async def _hold(service: Any, row_id: int, *, has_records: bool, has_calls: bool) -> None:
        held.append((row_id, has_records, has_calls))

    monkeypatch.setattr(enqueue_mod, "dispatch_pending_save", _hold)
    return held


@pytest.fixture
def refused_insert(monkeypatch: pytest.MonkeyPatch, svc: StatesService) -> list[BaseException]:
    """The store's insert of a pending save, raising the last error put in the list while it holds one."""
    errors: list[BaseException] = []
    insert = svc._store.outbox_insert

    async def _insert(**row: Any) -> int:
        if errors:
            raise errors[-1]
        return await insert(**row)

    monkeypatch.setattr(svc._store, "outbox_insert", _insert)
    return errors


async def _from_another_root(run: Callable[[], Awaitable[ApplyResult]]) -> ApplyResult:
    """``run`` in a root of execution of its own, which holds no unit."""

    async def _entered() -> ApplyResult:
        with state_context(StateContext(door=API_TOOLS_DOOR.name, candidates=None, thread=None)):
            return await run()

    return await spawn_root_task(_entered())


@pytest.mark.parametrize("written_first", [False, True])
async def test_a_write_made_elsewhere_after_the_save_stands_past_the_commit(
    svc: StatesService, states_pg: FakeStatesPg, written_first: bool
) -> None:
    async with svc.open_unit() as unit:
        if written_first:
            await unit.stage([_set("note", "outer"), _set("n", 1)])
        await unit.stage([_set("note", "inner")])
        saved = await svc.save_staged()

        await _from_another_root(
            lambda: svc.apply(
                "notes",
                _subject(),
                [{"op": "set", "path": ["note"], "value": "elsewhere"}],
                op_id=None,
                origin=_ORIGIN,
            )
        )
        await unit.stage([_set("n", 9, key="t2")])
        view = await svc.read("notes", _subject())
        assert view is not None
        assert view.data["note"] == "elsewhere"
        committed = await unit.commit()

    assert [result.applied for result in saved.results] == [True] * (3 if written_first else 1)
    assert len(committed.results) == 1
    assert committed.outbox_id != saved.outbox_id
    assert _stored(states_pg) == ({"note": "elsewhere", "n": 1} if written_first else {"note": "elsewhere"})
    assert _stored(states_pg, "t2") == {"n": 9}


async def test_a_batch_staged_after_the_save_is_laid_over_it(svc: StatesService, states_pg: FakeStatesPg) -> None:
    async with svc.open_unit() as unit:
        await unit.stage([_set("n", 1, op_id="first")])
        await svc.save_staged()
        [again] = await unit.stage([_set("n", 5, op_id="first")])
        [later] = await unit.stage([_set("note", "later")])
        await unit.commit()

    assert again.applied is False
    assert later.data == {"n": 1, "note": "later"}
    assert _stored(states_pg) == {"n": 1, "note": "later"}


async def test_the_save_leaves_the_deferred_calls_on_the_unit(
    svc: StatesService, states_pg: FakeStatesPg, dispatched: list[tuple[int, bool, bool]], probe: ProbeKind
) -> None:
    async with svc.open_unit() as unit:
        await unit.defer_call("echo", {"x": 1})
        await unit.stage([_set("n", 1)])
        saved = await svc.save_staged()
        assert saved.deferred_calls == 0
        assert [row["calls"] for row in states_pg.outbox.values()] == [[]]
        committed = await unit.commit()

    assert committed.deferred_calls == 1
    assert dispatched == [(int(saved.outbox_id or 0), True, False), (int(committed.outbox_id or 0), False, True)]


async def test_a_save_of_nothing_writes_nothing(
    svc: StatesService, states_pg: FakeStatesPg, dispatched: list[tuple[int, bool, bool]], probe: ProbeKind
) -> None:
    assert (await svc.save_staged()).outbox_id is None
    async with svc.open_unit() as unit:
        assert (await svc.save_staged()).outbox_id is None
        await unit.defer_call("echo", {"x": 1})
        assert (await svc.save_staged()).outbox_id is None
        await unit.stage([_set("n", 1)])
        assert (await svc.save_staged()).outbox_id is not None
        assert (await svc.save_staged()).outbox_id is None
        await unit.commit()
        assert (await svc.save_staged()).outbox_id is None
    assert len(states_pg.outbox) == len(dispatched) == 2


async def test_a_save_asks_nothing_of_a_deployment_without_states(unbound_svc: StatesService) -> None:
    assert (await unbound_svc.save_staged()).model_dump(exclude_defaults=True) == {}


@pytest.mark.parametrize("failure", [ConnectionError("the store is out of reach"), asyncio.CancelledError()])
async def test_a_failed_save_ends_the_unit_with_its_cause(
    svc: StatesService, states_pg: FakeStatesPg, refused_insert: list[BaseException], failure: BaseException
) -> None:
    async with svc.open_unit() as unit:
        await unit.stage([_set("n", 1)])
        refused_insert.append(failure)
        with pytest.raises(type(failure)) as raised:
            await svc.save_staged()
        assert raised.value is failure
        refused_insert.clear()

        assert await svc.read("notes", _subject()) is None
        acts: list[Callable[[], Awaitable[Any]]] = [
            lambda: unit.stage([_set("n", 2)]),
            lambda: unit.stage_replace("notes", _subject(), {"n": 2}, _ORIGIN),
            svc.save_staged,
            unit.commit,
        ]
        for act in acts:
            with pytest.raises(StateUnitSaveFailedError, match=type(failure).__name__) as refused:
                await act()
            assert refused.value.__cause__ is failure
            assert str(failure) in str(refused.value)
            assert isinstance(refused.value, StateUnitClosedError)
    assert states_pg.outbox == {}
    assert _stored(states_pg) is None


async def test_batches_staged_at_once_are_each_kept_or_refused_alone(
    svc: StatesService, states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = svc._store.read_record_view

    async def _suspending(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0)
        return await read(*args, **kwargs)

    monkeypatch.setattr(svc._store, "read_record_view", _suspending)
    async with svc.open_unit() as unit:
        staged = await asyncio.gather(
            unit.stage([_set("n", 0, key="k0")]),
            unit.stage([_set("n", "not-an-integer", key="refused")]),
            unit.stage([_set("n", 2, key="k2")]),
            svc.replace("notes", _subject("k3"), {"n": 3}, origin=_ORIGIN),
            return_exceptions=True,
        )
        committed = await unit.commit()

    assert [isinstance(outcome, BaseException) for outcome in staged] == [False, True, False, False]
    assert isinstance(staged[1], ValueValidationError)
    assert len(committed.results) == 3
    assert [_stored(states_pg, key) for key in ("k0", "refused", "k2", "k3")] == [{"n": 0}, None, {"n": 2}, {"n": 3}]


async def test_a_batch_staged_while_the_unit_is_saved_is_kept_for_the_commit(
    svc: StatesService, states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    inserting, go_on = asyncio.Event(), asyncio.Event()
    insert = svc._store.outbox_insert

    async def _slow(**row: Any) -> int:
        inserting.set()
        await park_until(go_on)
        return await insert(**row)

    monkeypatch.setattr(svc._store, "outbox_insert", _slow)
    async with svc.open_unit() as unit:
        await unit.stage([_set("n", 1)])
        saving = asyncio.create_task(svc.save_staged())
        await wait_reached(inserting, "the save's outbox insert")
        staging = asyncio.create_task(unit.stage([_set("note", "meanwhile")]))
        await asyncio.sleep(0)
        go_on.set()
        saved, _staged = await asyncio.gather(saving, staging)
        committed = await unit.commit()

    assert (len(saved.results), len(committed.results)) == (1, 1)
    assert _stored(states_pg) == {"n": 1, "note": "meanwhile"}


_COUNTING = StateTemplateDocument.model_validate(
    {
        "name": "counting",
        "schema": {"type": "object", "properties": {"n": {"type": "integer"}}},
        "template_jq": {
            "add": {
                "purpose": "update",
                "writes": [["n"]],
                "jq": {"content": '[{op: "set", path: ["n"], value: ((.n // 0) + 1)}]'},
            },
        },
    }
)


@pytest.fixture
async def counting(pg_svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> StatesService:
    """The states service with ``notes`` counting by the program ``add``, each read of a record suspending."""
    await pg_svc.put_declaration(
        StateDeclaration(
            name="notes",
            schema={"type": "object", "properties": {"note": {"type": "string"}}},
            subject_kinds=["thread"],
            default_subject_kind="thread",
        )
    )
    await pg_svc.put_template(_COUNTING, replace=False)
    await pg_svc.attach("notes", "counting", AttachBody(path=[]))
    read = pg_svc._store.read_record_view

    async def _suspending(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0)
        return await read(*args, **kwargs)

    monkeypatch.setattr(pg_svc._store, "read_record_view", _suspending)
    return pg_svc


async def test_programs_run_at_once_through_the_facet_each_count_from_what_the_other_left(
    counting: StatesService, states_pg: FakeStatesPg
) -> None:
    async with counting.open_unit() as unit:
        await asyncio.gather(
            *(
                counting.apply_template_jq("notes", _subject(), "add", None, op_id=None, origin=_ORIGIN)
                for _branch in range(3)
            )
        )
        await unit.commit()

    assert _stored(states_pg) == {"n": 3}


async def test_a_program_staged_through_the_facet_counts_from_a_write_that_landed_meanwhile(
    counting: StatesService, states_pg: FakeStatesPg
) -> None:
    async with counting.open_unit() as unit:
        served = await counting.apply_template_jq("notes", _subject(), "add", None, op_id=None, origin=_ORIGIN)

        async def _elsewhere() -> ApplyResult:
            applied = await counting.apply_template_jq("notes", _subject(), "add", None, op_id=None, origin=_ORIGIN)
            return ApplyResult(applied=applied.applied, data=applied.data, seq=applied.seq, skipped=applied.skipped)

        await _from_another_root(_elsewhere)
        await unit.commit()

    assert served.data == {"n": 1}
    assert _stored(states_pg) == {"n": 2}


async def test_a_program_with_no_unit_counts_from_a_write_that_landed_just_before_its_own(
    counting: StatesService, states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = counting._store
    write = store.apply_ops

    async def _overtaken(*args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(store, "apply_ops", write)
        await counting.apply(
            "notes", _subject(), [{"op": "set", "path": ["n"], "value": 5}], op_id=None, origin=_ORIGIN
        )
        return await write(*args, **kwargs)

    monkeypatch.setattr(store, "apply_ops", _overtaken)
    applied = await counting.apply_template_jq("notes", _subject(), "add", None, op_id=None, origin=_ORIGIN)
    assert applied.data == {"n": 6}
    assert _stored(states_pg) == {"n": 6}
