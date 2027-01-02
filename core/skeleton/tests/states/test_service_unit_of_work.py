"""The states facet's unit of work — staging, projection-served reads, the commit as one pending save.

Driven against the faithful in-memory Postgres (:class:`FakeStatesPg`) so the REAL
``StatesService`` + ``PostgresStatesStore`` run: the projection is computed with the same
applier the persisted write path runs, and ``commit`` writes one ``state_outbox`` row that the
applier then lands through the true store transaction (whole-subject rollback, the
op-idempotency ledger, the guard filter). Off the serving loop — as here — the commit applies the
save's records inline before it returns. Covers: a refused apply lands nothing and holds its
subjects; a staged batch commits once; a re-staged ``op_id`` in a later unit answers
``applied=False``; discard vs commit; a read after a staged update sees the staged value (the
``read`` door and a template program); a staged/applied divergence is reported by the applier; an
unresolved unit is discarded at teardown.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from tai42_contract.retry import RetryLevel
from tai42_contract.states import StateAttach, StateBinding, StateUpdate
from tai42_contract.states.errors import (
    OutcomeWriteRefusedError,
    RegimeViolationError,
    StatePendingSaveFailedError,
    ValueValidationError,
)
from tai42_contract.states.models import (
    AttachBody,
    StateBatchWrite,
    StateContext,
    StateDeclaration,
    StateSubject,
    StateTemplateDocument,
    SubjectCandidates,
    WriteOrigin,
)
from tai42_contract.states.unit import StateUnitClosedError
from tai42_contract.template import TemplatedText
from tai42_kit.time_testing import park_until, wait_reached

from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.outbox.apply import outbox_apply_scope
from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.states.service.unit import current_state_unit
from tai42_skeleton.tools.state_binding import apply_binding_updates

from .._fakes.settled_attaches import settled
from .conftest import FakeStatesPg, ProbeKind
from .fake_service_store import binding_app

pytestmark = pytest.mark.usefixtures("door_context")

_ORIGIN = WriteOrigin(consumer="run")

_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}, "note": {"type": "string"}}}


def _decl(schema: dict | None = None) -> StateDeclaration:
    return StateDeclaration(
        name="notes",
        schema=schema if schema is not None else _SCHEMA,
        subject_kinds=["thread"],
        default_subject_kind="thread",
    )


def _subject(key: str = "t1") -> StateSubject:
    return StateSubject(target_kind="agent", target_name="a", kind="thread", key=key)


def _set(field: str, value: object, *, guard: dict | None = None) -> dict:
    op: dict = {"op": "set", "path": [field], "value": value}
    if guard is not None:
        op["guard"] = guard
    return op


def _write(subject: StateSubject, ops: list[dict], *, op_id: str | None = None) -> StateBatchWrite:
    return StateBatchWrite(state="notes", subject=subject, ops=ops, op_id=op_id, origin=_ORIGIN)


async def _apply_as_another_writer(
    pg_svc: StatesService, subject: StateSubject, ops: list[dict], *, op_id: str | None
) -> None:
    """Another writer's apply, entered through its own door (a root of execution inherits none)."""
    with state_context(StateContext(door=API_TOOLS_DOOR.name, candidates=None, thread=None)):
        await pg_svc.apply("notes", subject, ops, op_id=op_id, origin=_ORIGIN)


async def test_a_root_task_does_not_inherit_the_ambient_unit(pg_svc: StatesService) -> None:
    # A unit of work is bound to the caller's scope alone: a root of execution spawned inside
    # it (``spawn_root_task``) inherits no ambient unit, so its reads go to the store rather
    # than the caller's staging. An ordinary ``create_task`` WOULD copy the unit; the contrast
    # is the point.
    seen: dict = {}

    async def _in_root() -> None:
        seen["root"] = current_state_unit()

    async def _in_copied() -> None:
        seen["copied"] = current_state_unit()

    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        assert current_state_unit() is unit
        root = spawn_root_task(_in_root())
        copied = asyncio.create_task(_in_copied())
        await asyncio.gather(root, copied)

    assert seen["root"] is None  # the root task saw no ambient unit
    assert seen["copied"] is unit  # a plain copy saw the caller's unit


async def test_stage_projects_without_writing_the_store(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        results = await unit.stage([_write(_subject(), [_set("n", 1)])])
        assert results[0].applied is True
        assert results[0].data == {"n": 1}
        # The staged write lands in the projection, never the store, until commit.
        assert not states_pg.records


async def test_read_your_own_writes_through_the_unit(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject(), [_set("n", 5)])])
        view = await pg_svc.read("notes", _subject())
        assert view is not None
        assert view.data == {"n": 5}
        assert not states_pg.records  # still not committed
        await unit.discard()


async def test_commit_lands_all_staged_writes_in_one_transaction(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject(), [_set("n", 1)])])
        await unit.stage([_write(_subject(), [_set("note", "hi")])])
        result = await unit.commit()
    assert result.outbox_id == "1"
    assert result.deferred_calls == 0
    assert [r.applied for r in result.results] == [True, True]
    assert not states_pg.outbox  # applied and removed in the apply's transaction
    view = await pg_svc.read("notes", _subject())
    assert view is not None
    assert view.data == {"n": 1, "note": "hi"}


async def test_the_write_doors_stage_into_an_open_unit_and_a_discard_writes_nothing(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    # Every write door (apply, merge-through-apply, replace) run while a unit is the ambient unit
    # STAGES into it rather than touching the store — so a discard truly discards every one.
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await pg_svc.apply("notes", _subject("t1"), [_set("n", 1)], op_id=None, origin=_ORIGIN)
        await pg_svc.merge("notes", _subject("t2"), {"note": "hi"}, origin=_ORIGIN)
        await pg_svc.replace("notes", _subject("t3"), {"n": 3}, origin=_ORIGIN)
        assert not states_pg.records  # staged in the unit, nothing in the store
        await unit.discard()
    assert not states_pg.records  # the discard drops every door's write — none leaked to the store


async def test_merge_through_a_door_reads_back_its_patch_and_a_later_read_sees_it(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        # Prime the subject's projection so the read-back is served from the unit — the bug's precondition.
        await pg_svc.apply("notes", _subject(), [_set("n", 1)], op_id=None, origin=_ORIGIN)
        merged = await pg_svc.merge("notes", _subject(), {"note": "hello"}, origin=_ORIGIN)
        assert merged.data == {"n": 1, "note": "hello"}  # the merge returns a record carrying its own patch
        later = await pg_svc.read("notes", _subject())
        assert later is not None
        assert later.data == {"n": 1, "note": "hello"}  # a later read in the same drive sees it
        assert not states_pg.records
        await unit.discard()


async def test_replace_through_a_door_reads_back_within_the_drive(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await pg_svc.apply("notes", _subject(), [_set("n", 1)], op_id=None, origin=_ORIGIN)
        replaced = await pg_svc.replace("notes", _subject(), {"note": "x"}, origin=_ORIGIN)
        assert replaced.data == {"note": "x"}  # a whole-document replace — the earlier n is gone
        later = await pg_svc.read("notes", _subject())
        assert later is not None
        assert later.data == {"note": "x"}
        assert not states_pg.records
        await unit.discard()


async def test_commit_applies_the_final_state_without_stale_replay_over_a_later_replace(pg_svc: StatesService) -> None:
    # A later whole-document replace must win at commit: the earlier staged op does NOT replay on top of it
    # (the bug let the earlier op resurrect a field the later replace had wiped, with no divergence signal).
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await pg_svc.apply("notes", _subject(), [_set("n", 1)], op_id=None, origin=_ORIGIN)
        await pg_svc.replace("notes", _subject(), {"note": "final"}, origin=_ORIGIN)
        await unit.commit()
    view = await pg_svc.read("notes", _subject())
    assert view is not None
    assert view.data == {"note": "final"}  # n=1 did not replay over the later replace


async def test_discard_drops_the_staging(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject(), [_set("n", 1)])])
        await unit.discard()
    assert not states_pg.records


async def test_unresolved_unit_is_discarded_at_teardown(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject(), [_set("n", 1)])])
        # neither commit nor discard — teardown discards it.
    assert not states_pg.records


async def test_a_save_refused_at_apply_lands_nothing_and_holds_its_subjects(
    pg_svc: StatesService, states_pg: FakeStatesPg, caplog: pytest.LogCaptureFixture
) -> None:
    # The schema narrows between stage and the apply: the save fails as a whole, nothing lands,
    # and every subject it writes is held until an operator retries or discards it.
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject("t1"), [_set("n", 1)])])
        await unit.stage([_write(_subject("t2"), [_set("n", 2)])])
        # No record yet, so the narrowing re-declare is accepted.
        await pg_svc.put_declaration(_decl({"type": "object", "properties": {"n": {"type": "string"}}}))
        with caplog.at_level(logging.ERROR, logger="tai42_skeleton.states.outbox.loud"):
            result = await unit.commit()
    assert result.outbox_id == "1"
    assert not states_pg.records
    row = states_pg.outbox[1]
    assert row["status"] == "failed"
    assert row["failed_phase"] == "records"
    assert "ValueValidationError" in row["last_error"]
    assert "pending save 1 failed in its records phase" in caplog.text
    for key in ("t1", "t2"):
        with pytest.raises(StatePendingSaveFailedError, match="has a failed pending save 1") as raised:
            await pg_svc.read("notes", _subject(key))
        assert raised.value.extra == {"save_id": "1"}


async def test_restage_same_op_id_in_a_later_unit_answers_not_applied(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as first:
        await first.stage([_write(_subject(), [_set("n", 1)], op_id="op-1")])
        await first.commit()  # the first unit commits once
    # A second unit re-stages the same op_id after the first committed.
    async with pg_svc.open_unit() as second:
        staged = await second.stage([_write(_subject(), [_set("n", 99)], op_id="op-1")])
        assert staged[0].applied is False  # the ledger already holds op-1 — provisional agrees
        result = await second.commit()
    assert result.results[0].applied is False
    view = await pg_svc.read("notes", _subject())
    assert view is not None
    assert view.data == {"n": 1}  # the replay never wrote n=99


async def test_restage_same_op_id_within_one_unit_answers_not_applied(pg_svc: StatesService) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        first = await unit.stage([_write(_subject(), [_set("n", 1)], op_id="dup")])
        second = await unit.stage([_write(_subject(), [_set("n", 2)], op_id="dup")])
        assert first[0].applied is True
        assert second[0].applied is False
        result = await unit.commit()
    assert [r.applied for r in result.results] == [True, False]


async def test_guard_skip_is_reported_and_matches_at_commit(pg_svc: StatesService) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        # The guard expects n == 5 but the base is empty, so the op guard-skips.
        staged = await unit.stage([_write(_subject(), [_set("n", 1, guard={"path": ["n"], "expected": 5})])])
        assert staged[0].skipped == [{"index": 0, "op": "set", "path": ["n"], "reason": "guard"}]
        result = await unit.commit()
    assert result.results[0].skipped == staged[0].skipped


async def test_an_apply_whose_ledger_moved_reports_the_divergence(
    pg_svc: StatesService, caplog: pytest.LogCaptureFixture
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        staged = await unit.stage([_write(_subject(), [_set("n", 1)], op_id="k1")])
        assert staged[0].applied is True  # k1 not yet in the ledger at stage time
        # Another writer commits op_id k1 before this unit's save applies — a root of execution so
        # its write goes to the store rather than staging into this scope's unit.
        await spawn_root_task(_apply_as_another_writer(pg_svc, _subject(), [_set("n", 9)], op_id="k1"))
        with caplog.at_level(logging.WARNING, logger="tai42_skeleton.states.outbox.apply"):
            result = await unit.commit()
    assert result.results[0].applied is True  # the provisional answer the run was served
    assert "pending save 1 diverged from its projection" in caplog.text
    assert "'field': 'applied', 'staged': True, 'applied': False" in caplog.text
    view = await pg_svc.read("notes", _subject())
    assert view is not None
    assert view.data == {"n": 9}  # the replay found k1 in the ledger and wrote nothing


async def test_stage_empty_ops_is_not_applied(pg_svc: StatesService) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        result = await unit.stage([_write(_subject(), [])])
        assert result[0].applied is False


@pytest.mark.parametrize("close", ["commit", "discard"])
async def test_a_closed_unit_raises_the_typed_closed_error(pg_svc: StatesService, close: str) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject(), [_set("n", 1)])])
        await getattr(unit, close)()
        message = "this unit of work is already committed or discarded"
        with pytest.raises(StateUnitClosedError, match=message):
            await unit.stage([_write(_subject(), [_set("n", 2)])])
        with pytest.raises(StateUnitClosedError, match=message):
            await unit.stage_replace("notes", _subject(), {"n": 2}, _ORIGIN)
        with pytest.raises(StateUnitClosedError, match=message):
            await unit.commit()
        with pytest.raises(StateUnitClosedError, match=message):
            await unit.discard()


async def test_teardown_discards_when_the_scope_raises(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    await pg_svc.put_declaration(_decl())

    async def _raising_scope() -> None:
        async with pg_svc.open_unit() as unit:
            await unit.stage([_write(_subject(), [_set("n", 1)])])
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await _raising_scope()
    assert not states_pg.records


async def test_an_apply_whose_guard_now_skips_reports_the_divergence(
    pg_svc: StatesService, caplog: pytest.LogCaptureFixture
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        # The guard expects n absent; the empty base satisfies it, so the op applies at stage.
        staged = await unit.stage([_write(_subject(), [_set("n", 1, guard={"path": ["n"], "expected": None})])])
        assert staged[0].applied is True
        assert staged[0].skipped == []
        # Another writer sets n before this unit's save applies (a root of execution, so the write
        # lands in the store, not this scope's unit); now the guard fails and the op skips.
        await spawn_root_task(_apply_as_another_writer(pg_svc, _subject(), [_set("n", 5)], op_id=None))
        with caplog.at_level(logging.WARNING, logger="tai42_skeleton.states.outbox.apply"):
            result = await unit.commit()
    assert result.results[0].skipped == []
    assert "'field': 'skipped'" in caplog.text
    view = await pg_svc.read("notes", _subject())
    assert view is not None
    assert view.data == {"n": 5}


_COMPOSING_TEMPLATE = StateTemplateDocument.model_validate(
    {
        "name": "tagmod",
        "schema": {
            "type": "object",
            "properties": {
                "tags": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}}
            },
        },
        "regimes": [{"path": ["tags"], "regime": "composing"}],
    }
)


async def test_stage_refuses_a_composing_shape_violation(pg_svc: StatesService) -> None:
    await pg_svc.put_declaration(_decl({"type": "object", "properties": {"n": {"type": "integer"}}}))
    await pg_svc.put_template(_COMPOSING_TEMPLATE, replace=False)
    await pg_svc.attach("notes", "tagmod", AttachBody(path=[]))
    async with pg_svc.open_unit() as unit:
        # A whole-path set over a composing path is refused at stage, exactly as an apply would be.
        with pytest.raises(RegimeViolationError, match="composing path"):
            await unit.stage([_write(_subject(), [{"op": "set", "path": ["tags"], "value": []}])])
        # The keyed op over the same composing path projects cleanly.
        staged = await unit.stage(
            [_write(_subject(), [{"op": "set_by_key", "path": ["tags"], "key_field": "id", "value": {"id": "a"}}])]
        )
        assert staged[0].applied is True
        assert staged[0].data == {"tags": [{"id": "a"}]}


_TEMPLATE = StateTemplateDocument.model_validate(
    {
        "name": "summary",
        "schema": {
            "type": "object",
            "properties": {
                "ledger": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}}
            },
        },
        "template_jq": {
            "count": {"purpose": "input", "jq": {"content": "(.ledger // []) | length"}},
            "add": {
                "purpose": "update",
                "writes": [["ledger"]],
                "jq": {"content": '[{op: "set", path: ["ledger"], value: ((.ledger // []) + [$input])}]'},
            },
        },
    }
)


async def _with_template(pg_svc: StatesService) -> None:
    await pg_svc.put_declaration(_decl({"type": "object", "properties": {"m": {"type": "integer"}}}))
    await pg_svc.put_template(_TEMPLATE, replace=False)
    await pg_svc.attach("notes", "summary", AttachBody(path=[]))


async def test_template_read_after_a_staged_update_sees_the_staged_value(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    await _with_template(pg_svc)
    async with pg_svc.open_unit() as unit:
        await unit.stage(
            [StateBatchWrite(state="notes", subject=_subject(), template_jq="add", input={"id": "x"}, origin=_ORIGIN)]
        )
        # The input program reads the projected record — it sees the staged ledger entry.
        result = await pg_svc.eval_template_jq("notes", _subject(), "count", {})
        assert result.value == 1
        assert not states_pg.records  # not committed yet
        committed = await unit.commit()
    assert committed.results[0].applied is True
    view = await pg_svc.read("notes", _subject())
    assert view is not None
    assert view.data == {"ledger": [{"id": "x"}]}


# A subject_expr jq yielding ``_subject()`` as a full object, so no ambient context is needed.
_SUBJECT_JQ = '{target_kind: "agent", target_name: "a", kind: "thread", key: "t1"}'


def _n7_binding() -> StateBinding:
    return StateBinding(
        states=[
            StateAttach(
                state="notes",
                subject_expr=TemplatedText(content=_SUBJECT_JQ),
                updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["n"], value: 7}]'))],
            )
        ]
    )


async def test_binding_updates_write_the_store_directly_with_no_unit_open(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    await pg_svc.put_declaration(_decl())
    await apply_binding_updates(binding_app(pg_svc), settled(_n7_binding()), {}, {}, door_id="d1")
    assert states_pg.records  # no unit open — the write lands in the store directly
    view = await pg_svc.read("notes", _subject())
    assert view is not None
    assert view.data == {"n": 7}


async def test_binding_updates_stage_into_an_open_unit_read_back_and_a_discard_clears_them(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    # The door/preset binding-update seam honours an open unit exactly as a plugin's own binding seam
    # does: stage into it (read-your-writes within the drive), never write around it; a discard clears it.
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await apply_binding_updates(binding_app(pg_svc), settled(_n7_binding()), {}, {}, door_id="d1")
        assert not states_pg.records  # staged into the unit, not written around it
        view = await pg_svc.read("notes", _subject())
        assert view is not None
        assert view.data == {"n": 7}  # read-your-writes within the drive
        await unit.discard()
    assert not states_pg.records  # the discard cleared the staged binding write


async def test_binding_updates_commit_lands_through_the_unit(pg_svc: StatesService) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await apply_binding_updates(binding_app(pg_svc), settled(_n7_binding()), {}, {}, door_id="d1")
        result = await unit.commit()
    assert result.outbox_id is not None
    view = await pg_svc.read("notes", _subject())
    assert view is not None
    assert view.data == {"n": 7}


# -- once-per-batch validation and the compare-and-set commit -------------------------------------------


class _Counter:
    def __init__(self) -> None:
        self.stage = 0
        self.commit = 0
        self.committing = False


@pytest.fixture
def validations(monkeypatch: pytest.MonkeyPatch) -> _Counter:
    """Count every whole-document validation, split stage / commit by the commit window."""
    from tai42_skeleton.states.service import unit as unit_mod
    from tai42_skeleton.states.service import write_set_commit as commit_mod
    from tai42_skeleton.states.store import writes as writes_mod

    counter = _Counter()
    real = unit_mod.validate_document

    def counted(*args: Any, **kwargs: Any) -> None:
        if counter.committing:
            counter.commit += 1
        else:
            counter.stage += 1
        real(*args, **kwargs)

    monkeypatch.setattr(unit_mod, "validate_document", counted)
    monkeypatch.setattr(commit_mod, "validate_document", counted)
    monkeypatch.setattr(writes_mod, "validate_document", counted)
    return counter


@pytest.fixture
def cas(pg_svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Record each compare-and-set subject write's outcome (``True`` landed, ``False`` replayed)."""
    outcomes: list[bool] = []
    real = pg_svc._store.write_projected

    async def spy(*args: Any, **kwargs: Any) -> Any:
        landed, seq = await real(*args, **kwargs)
        outcomes.append(landed)
        return landed, seq

    monkeypatch.setattr(pg_svc._store, "write_projected", spy)
    return outcomes


async def _commit(unit: Any, counter: _Counter | None = None) -> Any:
    if counter is not None:
        counter.committing = True
    try:
        return await unit.commit()
    finally:
        if counter is not None:
            counter.committing = False


async def test_a_refused_batch_leaves_nothing_of_itself_staged(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject(), [_set("note", "kept")])])
        with pytest.raises(ValueValidationError):
            await unit.stage(
                [
                    _write(_subject(), [_set("n", 1)], op_id="first"),
                    _write(_subject("t2"), [_set("n", "not-an-integer")]),
                ]
            )
        view = await pg_svc.read("notes", _subject())
        assert view is not None
        assert view.data == {"note": "kept"}  # the refused batch's first item is not staged
        assert await pg_svc.read("notes", _subject("t2")) is None
        result = await unit.commit()
    assert len(result.results) == 1
    # The refused batch's op_id was released with it: a later stage of it applies.
    async with pg_svc.open_unit() as later:
        staged = await later.stage([_write(_subject(), [_set("n", 1)], op_id="first")])
        assert staged[0].applied is True
        await later.discard()


async def test_stage_validates_once_per_touched_subject(pg_svc: StatesService, validations: _Counter) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage(
            [
                _write(_subject("t1"), [_set("n", 1)]),
                _write(_subject("t1"), [_set("note", "a")]),
                _write(_subject("t1"), [_set("n", 2)]),
                _write(_subject("t2"), [_set("n", 3)]),
            ]
        )
        assert validations.stage == 2
        await unit.stage([_write(_subject("t1"), [_set("n", 4)])])
        assert validations.stage == 3
        await unit.discard()


async def test_the_refusal_names_the_state_and_subject_not_the_item(pg_svc: StatesService) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        with pytest.raises(
            ValueValidationError,
            match=r"state 'notes' subject agent/a/thread/t1: record invalid under the state schema at \$\.n",
        ):
            await unit.stage([_write(_subject(), [_set("n", "x")])])
        await unit.discard()


async def test_a_batch_whose_final_document_is_valid_is_accepted(pg_svc: StatesService) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        staged = await unit.stage([_write(_subject(), [_set("n", "intermediate")]), _write(_subject(), [_set("n", 2)])])
        assert staged[1].data == {"n": 2}
        await unit.commit()
    view = await pg_svc.read("notes", _subject())
    assert view is not None
    assert view.data == {"n": 2}


async def test_an_unmoved_commit_writes_the_projection_with_no_validation(
    pg_svc: StatesService, states_pg: FakeStatesPg, validations: _Counter, cas: list[bool]
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject("t1"), [_set("n", 1)]), _write(_subject("t1"), [_set("note", "x")])])
        await unit.stage([_write(_subject("t2"), [_set("n", 2)])])
        result = await _commit(unit, validations)
    assert validations.commit == 0
    assert cas == [True, True]
    assert [r.applied for r in result.results] == [True, True, True]
    view = await pg_svc.read("notes", _subject("t1"))
    assert view is not None
    assert view.data == {"n": 1, "note": "x"}
    # One state_writes row per item, sharing the subject's one committed seq.
    t1_rows = [w for w in states_pg.writes if w["subject_key"] == "t1"]
    assert [w["paths"] for w in t1_rows] == [[["n"]], [["note"]]]
    assert len({w["seq"] for w in t1_rows}) == 1


async def test_a_moved_base_replays_and_validates_once_per_batch(
    pg_svc: StatesService, states_pg: FakeStatesPg, validations: _Counter, cas: list[bool]
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        # An intermediate document that is invalid, a final one that is valid.
        await unit.stage([_write(_subject(), [_set("n", "x")]), _write(_subject(), [_set("n", 2)])])
        await unit.stage([_write(_subject(), [_set("note", "b")])])
        await spawn_root_task(_apply_as_another_writer(pg_svc, _subject(), [_set("note", "moved")], op_id=None))
        result = await _commit(unit, validations)
    assert cas == [False]
    assert validations.commit == 2  # once per (batch, subject)
    assert [r.applied for r in result.results] == [True, True, True]
    view = await pg_svc.read("notes", _subject())
    assert view is not None
    assert view.data == {"n": 2, "note": "b"}


async def test_a_version_bump_between_stage_and_commit_replays(
    pg_svc: StatesService, states_pg: FakeStatesPg, cas: list[bool]
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject(), [_set("n", 1)])])
        await pg_svc.put_declaration(_decl({"type": "object", "properties": {"n": {"type": "integer"}, "x": {}}}))
        await unit.commit()
    assert cas == [False]
    view = await pg_svc.read("notes", _subject())
    assert view is not None
    assert view.data == {"n": 1}


async def test_an_invalid_final_document_on_replay_fails_the_save_and_lands_nothing(
    pg_svc: StatesService, states_pg: FakeStatesPg, cas: list[bool]
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject("t1"), [_set("n", 1)])])
        await unit.stage([_write(_subject("t2"), [_set("n", 2)])])
        await pg_svc.put_declaration(_decl({"type": "object", "properties": {"n": {"type": "string"}}}))
        await unit.commit()
    assert not states_pg.records
    assert not states_pg.writes
    assert states_pg.outbox[1]["status"] == "failed"
    assert "state 'notes' subject agent/a/thread/t1" in states_pg.outbox[1]["last_error"]


async def test_replayed_rows_carry_each_items_stage_time_origin(
    pg_svc: StatesService, states_pg: FakeStatesPg, cas: list[bool]
) -> None:
    await pg_svc.put_declaration(_decl())
    ctx = StateContext(
        door="api:conversations-messages",
        candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={}),
        thread="t1",
        actor="alice",
        turn_id="turn-1",
        inbound_id="in-1",
    )
    async with pg_svc.open_unit() as unit:
        with state_context(ctx):
            await unit.stage([_write(_subject(), [_set("n", 1)])])
        await spawn_root_task(_apply_as_another_writer(pg_svc, _subject(), [_set("note", "moved")], op_id=None))
        await unit.commit()
    assert cas == [False]
    replayed = [w for w in states_pg.writes if w["paths"] == [["n"]]]
    assert [(w["door"], w["actor"], w["turn_id"]) for w in replayed] == [
        ("api:conversations-messages", "alice", "turn-1")
    ]


async def test_projected_rows_carry_each_items_paths_and_origin(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    await pg_svc.put_declaration(_decl())
    ctx = StateContext(
        door="hook",
        candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={"thread": "t1"}),
        thread=None,
        actor="bob",
    )
    async with pg_svc.open_unit() as unit:
        with state_context(ctx):
            await unit.stage([_write(_subject(), [_set("n", 1)], op_id="w1"), _write(_subject(), [_set("note", "y")])])
        await unit.commit()
    rows = [(w["paths"], w["door"], w["actor"], w["op_id"]) for w in states_pg.writes]
    assert rows == [([["n"]], "hook", "bob", "w1"), ([["note"]], "hook", "bob", None)]
    assert ("notes", "agent", "a", "thread", "t1", "w1") in states_pg.applied_ops


async def test_commit_writes_on_a_callers_connection_opens_no_transaction(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject(), [_set("n", 1)])])
        staged, records = list(unit._staged), list(unit._records)
        await unit.discard()

    class _RollbackError(Exception):
        pass

    observed: dict[str, Any] = {}

    async def _commit_then_roll_back() -> None:
        async with pg_svc._store.begin() as conn:
            before = states_pg.transactions
            results = await pg_svc._commit_writes(staged, staged=records, conn=conn)
            observed["own_transactions"] = states_pg.transactions - before
            observed["applied"] = results[0].applied
            observed["written"] = bool(states_pg.records)
            raise _RollbackError

    with pytest.raises(_RollbackError):
        await _commit_then_roll_back()
    assert observed == {"own_transactions": 0, "applied": True, "written": True}
    assert not states_pg.records  # the caller's rollback undid every write


async def test_a_concurrent_ledger_insert_of_a_staged_op_id_falls_back_to_replay(
    pg_svc: StatesService, states_pg: FakeStatesPg, cas: list[bool]
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject(), [_set("n", 1)], op_id="shared")])
        # Another writer lands the same op_id on the subject without touching its record.
        skipped = _set("n", 9, guard={"path": ["n"], "expected": 5})
        await spawn_root_task(_apply_as_another_writer(pg_svc, _subject(), [skipped], op_id="shared"))
        result = await unit.commit()
    assert cas == [False]
    assert result.results[0].applied is True  # the provisional answer; the applier reports the divergence
    assert await pg_svc.read("notes", _subject()) is None


@pytest.mark.parametrize("staged_kind", ["replace", "ops", "template_jq"])
async def test_a_write_replayed_onto_a_recreated_state_is_admitted_by_the_new_declaration(
    pg_svc: StatesService, states_pg: FakeStatesPg, cas: list[bool], staged_kind: str
) -> None:
    """Every staged write kind replayed after its state was deleted and re-declared with other
    subject kinds is refused by the re-declared kinds: the save fails loudly and nothing of it lands."""
    await _with_template(pg_svc)
    async with pg_svc.open_unit() as unit:
        if staged_kind == "replace":
            await unit.stage_replace("notes", _subject(), {"m": 1}, _ORIGIN)
        elif staged_kind == "ops":
            await unit.stage([_write(_subject(), [_set("m", 1)])])
        else:
            await unit.stage(
                [
                    StateBatchWrite(
                        state="notes", subject=_subject(), template_jq="add", input={"id": "x"}, origin=_ORIGIN
                    )
                ]
            )
        await pg_svc.delete_declaration("notes")
        await pg_svc.put_declaration(
            StateDeclaration(name="notes", schema=_SCHEMA, subject_kinds=["case"], default_subject_kind="case")
        )
        await unit.commit()
    assert cas == [False]
    assert not states_pg.records
    assert not states_pg.writes
    assert states_pg.outbox[1]["status"] == "failed"
    assert (
        "SubjectRefusedError: subject kind 'thread' is not declared by state 'notes'"
        in states_pg.outbox[1]["last_error"]
    )


# -- one record under two names --------------------------------------------------------------------


def _document(pg: FakeStatesPg, key: str = "t1") -> dict[str, Any] | None:
    row = pg.records.get(("notes", "agent", "a", "thread", key))
    return None if row is None else row["data"]


async def _merged(pg_svc: StatesService, old: str, new: str) -> None:
    """Declare ``notes`` and merge the subject ``old`` into ``new``, neither holding a record."""
    await pg_svc.put_declaration(_decl())
    await pg_svc.fold("notes", _subject(old), _subject(new), "switch", origin=_ORIGIN)


async def test_a_unit_writing_through_both_names_of_one_record_keeps_one_copy(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    await _merged(pg_svc, "z-old", "a-new")
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject("z-old"), [_set("n", 1), _set("note", "first")])])
        [second] = await unit.stage([_write(_subject("a-new"), [_set("n", 2)])])
        assert second.data == {"n": 2, "note": "first"}
        through_old = await pg_svc.read("notes", _subject("z-old"))
        assert through_old is not None
        assert through_old.data == {"n": 2, "note": "first"}
        await unit.commit()
    assert _document(states_pg, "a-new") == {"n": 2, "note": "first"}


async def test_a_batch_writing_through_both_names_of_one_record_lands_in_the_order_written(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    await _merged(pg_svc, "z-old", "a-new")
    results = await pg_svc.apply_batch(
        [_write(_subject("z-old"), [_set("n", 1)]), _write(_subject("a-new"), [_set("n", 2)])]
    )
    assert [result.data for result in results] == [{"n": 1}, {"n": 2}]
    assert _document(states_pg, "a-new") == {"n": 2}


async def test_names_merged_after_they_were_staged_land_in_the_order_written(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    await pg_svc.put_declaration(_decl())

    async def _merge() -> None:
        with state_context(StateContext(door=API_TOOLS_DOOR.name, candidates=None, thread=None)):
            await pg_svc.fold("notes", _subject("z-old"), _subject("a-new"), "switch", origin=_ORIGIN)

    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject("z-old"), [_set("n", 1), _set("note", "first")])])
        await unit.stage([_write(_subject("a-new"), [_set("n", 2)])])
        await spawn_root_task(_merge())
        await unit.commit()
    assert _document(states_pg, "a-new") == {"n": 2, "note": "first"}


async def test_a_save_through_a_merged_name_holds_the_survivor_with_no_record(pg_svc: StatesService) -> None:
    await _merged(pg_svc, "old", "new")
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject("old"), [_set("n", 1)])])
        _items, [held], _calls, _results = unit.pending_save()
        assert held.canonical == _subject("new")
        await unit.discard()
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject("new"), [_set("n", 1)])])
        _items, [held], _calls, _results = unit.pending_save()
        assert held.aliases == [_subject("old")]
        await unit.discard()


# -- an act that removes or moves a record between a staged write and the commit -------------------


@pytest.mark.parametrize("act", ["erase", "clear_subject", "fold"])
async def test_a_commit_never_writes_back_what_the_unit_removed_or_merged(
    pg_svc: StatesService, states_pg: FakeStatesPg, act: str
) -> None:
    await pg_svc.put_declaration(_decl())
    await pg_svc.replace("notes", _subject("kept"), {"n": 7}, origin=_ORIGIN)
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject(), [_set("n", 1)])])
        if act == "erase":
            await pg_svc.erase("notes", _subject(), origin=_ORIGIN)
        elif act == "clear_subject":
            await pg_svc.clear_subject("agent", "a", "thread", "t1")
        else:
            await pg_svc.fold("notes", _subject(), _subject("kept"), "switch", origin=_ORIGIN)
        view = await pg_svc.read("notes", _subject())
        assert (None if view is None else view.data) == ({"n": 7} if act == "fold" else None)
        await unit.commit()
    assert _document(states_pg) is None
    assert _document(states_pg, "kept") == {"n": 7}


async def test_a_write_staged_after_an_erase_starts_from_no_record(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject(), [_set("n", 1)])])
        await pg_svc.erase("notes", _subject(), origin=_ORIGIN)
        [again] = await unit.stage([_write(_subject(), [_set("note", "new")])])
        assert again.data == {"note": "new"}
        await unit.commit()
    assert _document(states_pg) == {"note": "new"}


# -- op-ids ----------------------------------------------------------------------------------------


async def test_one_op_id_staged_on_two_subjects_applies_on_each(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        results = await unit.stage(
            [_write(_subject(key), [_set("n", 1)], op_id="shared") for key in ("t1", "t2", "t1")]
        )
        await unit.commit()
    assert [result.applied for result in results] == [True, True, False]
    assert _document(states_pg) == _document(states_pg, "t2") == {"n": 1}


async def test_an_op_id_repeated_through_a_merged_name_is_a_repeat(pg_svc: StatesService) -> None:
    await pg_svc.put_declaration(_decl())
    await pg_svc.apply("notes", _subject("old"), [_set("n", 1)], op_id="once", origin=_ORIGIN)
    await pg_svc.fold("notes", _subject("old"), _subject("new"), "merge", origin=_ORIGIN)
    async with pg_svc.open_unit() as unit:
        results = await unit.stage([_write(_subject(key), [_set("n", 2)], op_id="once") for key in ("old", "new")])
        await unit.discard()
    assert [result.applied for result in results] == [False, False]


_CLOSING = StateTemplateDocument.model_validate(
    {
        "name": "closing",
        "schema": {"type": "object", "properties": {"closed": {"type": "boolean"}}},
        "template_jq": {
            "close": {
                "purpose": "update",
                "writes": [["closed"]],
                "jq": {
                    "content": 'if .closed then error("already closed") '
                    'else [{op: "set", path: ["closed"], value: true}] end'
                },
            },
        },
    }
)


@pytest.mark.parametrize("staged", [False, True])
async def test_a_repeated_op_id_does_not_run_its_program(
    pg_svc: StatesService, states_pg: FakeStatesPg, staged: bool
) -> None:
    await pg_svc.put_declaration(_decl())
    await pg_svc.put_template(_CLOSING, replace=False)
    await pg_svc.attach("notes", "closing", AttachBody(path=[]))

    async def _close(op_id: str) -> bool:
        return (await pg_svc.apply_template_jq("notes", _subject(), "close", None, op_id=op_id, origin=_ORIGIN)).applied

    if staged:
        async with pg_svc.open_unit() as unit:
            assert await _close("once") is True
            assert await _close("once") is False
            await unit.commit()
        async with pg_svc.open_unit() as unit:
            assert await _close("once") is False
            await unit.discard()
    else:
        assert await _close("once") is True
        assert await _close("once") is False
    with pytest.raises(ValueValidationError, match="already closed"):
        await _close("another")
    assert _document(states_pg) == {"closed": True}


# -- the trace stamp -------------------------------------------------------------------------------


async def test_a_staged_write_leaves_its_callers_ops_as_they_were(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    items = {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}}
    template = {
        "name": "traced",
        "schema": {"type": "object", "properties": {"items": items}},
        "trace": {"enabled": True},
    }
    await pg_svc.put_declaration(_decl())
    await pg_svc.put_template(StateTemplateDocument.model_validate(template), replace=False)
    await pg_svc.attach("notes", "traced", AttachBody(path=[]))
    ops = [{"op": "set_by_key", "path": ["items"], "key_field": "id", "value": {"id": "a"}}]
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject(), ops)])
        assert ops == [{"op": "set_by_key", "path": ["items"], "key_field": "id", "value": {"id": "a"}}]
        await unit.commit()
    document = _document(states_pg)
    assert document is not None
    assert set(document["items"][0]) == {"id", "_trace"}


# -- deferred calls --------------------------------------------------------------------------------


@pytest.mark.parametrize("on_outcome", [False, True])
async def test_a_call_deferred_beside_a_commit_is_saved_with_it(
    pg_svc: StatesService, probe: ProbeKind, monkeypatch: pytest.MonkeyPatch, on_outcome: bool
) -> None:
    await pg_svc.put_declaration(_decl())
    capturing, go_on = asyncio.Event(), asyncio.Event()
    capture = probe.capture

    async def _slow(target: str, arguments: dict[str, Any], *, retry: RetryLevel) -> dict[str, Any]:
        capturing.set()
        await park_until(go_on)
        return await capture(target, arguments, retry=retry)

    monkeypatch.setattr(probe, "capture", _slow)
    turn = StateContext(
        door="channel:twilio",
        candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={}),
        thread="t1",
        turn_id="turn-1",
    )
    with state_context(turn):
        async with pg_svc.open_unit() as unit:
            defer = unit.defer_call_on_outcome if on_outcome else unit.defer_call
            deferring = asyncio.create_task(defer("echo", {"x": 1}))
            await wait_reached(capturing, "the call's capture")
            committing = asyncio.create_task(unit.commit())
            await asyncio.sleep(0)
            go_on.set()
            _, result = await asyncio.gather(deferring, committing)
            with pytest.raises(StateUnitClosedError):
                await defer("echo", {"x": 2})
    assert (result.outcome_calls if on_outcome else result.deferred_calls) == 1


@pytest.mark.parametrize("on_outcome", [False, True])
async def test_a_call_is_deferred_at_the_retry_level_its_door_passes(
    pg_svc: StatesService, probe: ProbeKind, on_outcome: bool
) -> None:
    turn = StateContext(
        door="channel:twilio",
        candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={}),
        thread="t1",
        turn_id="turn-1",
    )
    with state_context(turn):
        async with pg_svc.open_unit() as unit:
            defer = unit.defer_call_on_outcome if on_outcome else unit.defer_call
            await defer("echo", {}, retry=RetryLevel.NOT_KNOWN)
            await defer("echo", {})
            await unit.discard()
    assert probe.levels == [RetryLevel.NOT_KNOWN, RetryLevel.NEVER_REACHED]


async def test_a_hold_on_the_reply_is_refused_in_a_deferred_call_and_kept_in_a_run_it_resumes(
    pg_svc: StatesService, probe: ProbeKind
) -> None:
    turn = StateContext(
        door="continuation",
        candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={}),
        thread="t1",
        turn_id="turn-1",
    )

    async def _resumed() -> int:
        with state_context(turn):
            async with pg_svc.open_unit() as unit:
                await unit.defer_call_on_outcome("echo", {})
                held = unit._outcome.call_count()
                await unit.discard()
        return held

    with state_context(turn), outbox_apply_scope(1, frozenset(), "claim-1"):
        async with pg_svc.open_unit() as unit:
            with pytest.raises(OutcomeWriteRefusedError, match="deferred call"):
                await unit.defer_call_on_outcome("echo", {})
            await unit.discard()
        assert await spawn_root_task(_resumed()) == 1
