"""The states service's record doors (replace / merge / apply / erase / fold) and the
listing / search / prune reads — driven against the in-memory ``FakeStatesStore``."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.states.errors import (
    InvalidPathError,
    StatesNotConfiguredError,
    SubjectFoldError,
    ValueValidationError,
)
from tai42_contract.states.models import (
    AttachBody,
    StateBatchWrite,
    StateContext,
    StateDeclaration,
    SubjectCandidates,
    WriteOrigin,
)
from tai42_kit.states.record_validation import RecordValidator

from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.states.service import records as records_mod

from .._fakes.states_gate import set_states_service_gate
from .conftest import FakeStatesPg
from .fake_service_store import _ORIGIN, _STATE, FakeStatesStore, _subject, _template_doc, counted_begins

pytestmark = pytest.mark.usefixtures("door_context")


async def test_replace_writes_and_reads_back(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    view = await svc.replace("alerts", _subject(), {"n": 5}, origin=_ORIGIN)
    assert view.data == {"n": 5}


async def test_replace_refuses_non_object(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    with pytest.raises(ValueValidationError, match="must be a JSON object"):
        await svc.replace("alerts", _subject(), ["not", "an", "object"], origin=_ORIGIN)  # type: ignore[arg-type]


async def test_merge_applies_top_level_patch(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    view = await svc.merge("alerts", _subject(), {"n": 7}, origin=_ORIGIN)
    assert view.data == {"n": 7}


async def test_merge_refuses_non_object(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    with pytest.raises(ValueValidationError, match="merge patch must be a JSON object"):
        await svc.merge("alerts", _subject(), [1, 2], origin=_ORIGIN)  # type: ignore[arg-type]


async def test_merge_empty_patch_no_record_returns_empty_view(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    view = await svc.merge("alerts", _subject(), {}, origin=_ORIGIN)
    assert view.data == {}
    assert view.seq == 0.0


async def test_apply_refuses_non_list_ops(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    with pytest.raises(InvalidPathError, match="ops must be a list"):
        await svc.apply("alerts", _subject(), "nope", op_id=None, origin=_ORIGIN)  # type: ignore[arg-type]


async def test_apply_empty_ops_is_a_noop_result(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    result = await svc.apply("alerts", _subject(), [], op_id=None, origin=_ORIGIN)
    assert result.applied is False
    assert result.data is None


async def test_apply_reports_which_of_two_like_ops_its_guard_skipped(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    landed = {"op": "set", "path": ["n"], "value": 2}
    refused = {"op": "set", "path": ["n"], "value": 3, "guard": {"path": ["n"], "expected": 5}}
    result = await svc.apply("alerts", _subject(), [landed, refused], op_id=None, origin=_ORIGIN)
    assert result.data == {"n": 2}
    assert result.skipped == [{"index": 1, "op": "set", "path": ["n"], "reason": "guard"}]


async def test_apply_a_failing_guard_leaves_the_record_and_reports_one_guard_skip(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    await svc.replace("alerts", _subject(), {"n": 1}, origin=_ORIGIN)
    guarded = {"op": "set", "path": ["n"], "value": 2, "guard": {"path": ["n"], "expected": 5}}
    result = await svc.apply("alerts", _subject(), [guarded], op_id=None, origin=_ORIGIN)
    assert result.skipped == [{"index": 0, "op": "set", "path": ["n"], "reason": "guard"}]
    view = await svc.read("alerts", _subject())
    assert view is not None
    assert view.data == {"n": 1}


async def test_erase_removes_the_record(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    await svc.replace("alerts", _subject(), {"n": 1}, origin=_ORIGIN)
    await svc.erase("alerts", _subject(), origin=_ORIGIN)
    assert await svc.read("alerts", _subject()) is None


async def test_clear_subject_erases_the_subject_across_states_and_returns_the_count(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    await svc.replace("alerts", _subject(), {"n": 1}, origin=_ORIGIN)
    await svc.replace("alerts", _subject(key="other"), {"n": 2}, origin=_ORIGIN)

    erased = await svc.clear_subject("agent", "a", "thread", "t1")

    assert erased == 1
    assert await svc.read("alerts", _subject()) is None
    survivor = await svc.read("alerts", _subject(key="other"))
    assert survivor is not None
    assert survivor.data == {"n": 2}


async def test_fold_delegates_to_the_store(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    report = await svc.fold("alerts", _subject(key="old"), _subject(key="new"), "switch", origin=_ORIGIN)
    assert report["mode"] == "switch"
    assert report["into"]["key"] == "new"


async def test_fold_refuses_an_unknown_mode(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    with pytest.raises(SubjectFoldError, match="unknown fold mode"):
        await svc.fold("alerts", _subject(key="old"), _subject(key="new"), "bogus", origin=_ORIGIN)


async def test_list_subjects_pages_with_a_next_cursor(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    store: FakeStatesStore = svc._store  # type: ignore[assignment]
    store.records[("alerts", "agent", "a", "thread", "t1")] = {"n": 1}
    store.records[("alerts", "agent", "a", "thread", "t2")] = {"n": 2}
    page = await svc.list_subjects("alerts", limit=1)
    assert len(page["subjects"]) == 1
    assert page["next_cursor"] is not None  # a full page hands back a cursor


async def test_list_subjects_undeclared_raises(svc: StatesService) -> None:
    with pytest.raises(RecordOutOfReachError):
        await svc.list_subjects("nope")


async def test_search_matches_containment(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    store: FakeStatesStore = svc._store  # type: ignore[assignment]
    store.records[("alerts", "agent", "a", "thread", "t1")] = {"n": 1}
    store.records[("alerts", "agent", "a", "thread", "t2")] = {"n": 2}
    page = await svc.search("alerts", {"n": 1})
    assert [m["subject"]["key"] for m in page["matches"]] == ["t1"]
    assert page["next_cursor"] is None


async def test_search_refuses_empty_filters(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    with pytest.raises(ValueValidationError, match="non-empty filters"):
        await svc.search("alerts", {})


async def test_search_undeclared_raises(svc: StatesService) -> None:
    with pytest.raises(RecordOutOfReachError):
        await svc.search("nope", {"n": 1})


async def test_validate_record_fits(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    result = await svc.validate_record("alerts", {"n": 5})
    assert result.fits is True
    assert result.reasons == []


async def test_validate_record_misfit_reports_every_reason(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    result = await svc.validate_record("alerts", {"n": "not-an-integer"})
    assert result.fits is False
    assert any(r.path == "$.n" for r in result.reasons)


async def test_validate_record_refuses_a_non_object(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    with pytest.raises(ValueValidationError, match="must be a JSON object"):
        await svc.validate_record("alerts", ["not", "an", "object"])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("doc", "fits"),
    [
        ({"n": 5, "box": {"y": 1, "_trace": {"at": "2026-01-01T00:00:00Z"}}}, True),
        ({"n": "not-an-integer", "box": {"y": "not-an-integer"}}, False),
    ],
)
async def test_validate_record_matches_the_store_free_validator(svc: StatesService, doc: dict, fits: bool) -> None:
    # The effective schema carries a tracing attachment at ``box``, so the parity covers the
    # composed fragment and its stamped ``_trace`` member, not the base schema alone.
    await svc.put_declaration(_STATE)
    await svc.put_template(_template_doc("box-mod", trace={"enabled": True}), replace=False)
    await svc.attach("alerts", "box-mod", AttachBody(path=["box"]))
    offline = RecordValidator(await svc.effective_schema_for("alerts"))
    live = await svc.validate_record("alerts", doc)
    assert live.fits is fits
    assert live == offline.validate(doc)


def _defs_fragment(kind: str) -> dict:
    """A fragment whose ``tag`` field refers into the fragment's own ``$defs``."""
    return {"type": "object", "properties": {"tag": {"$ref": "#/$defs/t"}}, "$defs": {"t": {"type": kind}}}


@pytest.mark.parametrize(("doc", "fits"), [({"n": 5, "box": {"tag": "x"}}, True), ({"n": 5, "box": {"tag": 1}}, False)])
async def test_validate_record_matches_the_store_free_validator_after_a_template_replace(
    svc: StatesService, doc: dict, fits: bool
) -> None:
    await svc.put_declaration(_STATE)
    await svc.put_template(_template_doc("box-mod"), replace=False)
    await svc.attach("alerts", "box-mod", AttachBody(path=["box"]))
    await svc.put_template(_template_doc("box-mod", schema=_defs_fragment("string")), replace=True)
    offline = RecordValidator(await svc.effective_schema_for("alerts"))
    live = await svc.validate_record("alerts", doc)
    assert live.fits is fits
    assert live == offline.validate(doc)
    if not fits:
        assert [r.path for r in live.reasons] == ["$.box.tag"]


async def test_every_door_stores_an_effective_schema_the_store_free_validator_accepts(svc: StatesService) -> None:
    store: FakeStatesStore = svc._store  # type: ignore[assignment]

    def constructs() -> None:
        RecordValidator(store.declarations["alerts"]["effective_schema"])

    declared = {"schema": {"type": "object", "properties": {"k": {"type": "integer"}}}}
    await svc.put_declaration(_STATE)
    constructs()
    await svc.put_template(
        _template_doc("box-mod", schema=_defs_fragment("string"), declarations=declared), replace=False
    )
    await svc.attach("alerts", "box-mod", AttachBody(path=["box"], declarations={"k": 1}))
    constructs()
    await svc.update_attachment_declarations("alerts", "box-mod", {"k": 2})
    constructs()
    await svc.put_template(
        _template_doc("box-mod", schema=_defs_fragment("integer"), declarations=declared), replace=True
    )
    constructs()
    await svc.put_template(_template_doc("sub-mod", schema=_defs_fragment("string")), replace=False)
    await svc.attach("alerts", "sub-mod", AttachBody(path=["sub"]))
    constructs()
    await svc.detach("alerts", "sub-mod")
    constructs()
    await svc.put_declaration(
        StateDeclaration(
            name="alerts",
            schema={"type": "object", "properties": {"n": {"type": "integer"}, "m": {"type": "string"}}},
            subject_kinds=["thread"],
            default_subject_kind="thread",
        )
    )
    constructs()


async def test_validate_record_non_object_refusal_matches_the_store_free_validator(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    offline = RecordValidator(await svc.effective_schema_for("alerts"))
    with pytest.raises(ValueValidationError) as live:
        await svc.validate_record("alerts", ["not", "an", "object"])  # type: ignore[arg-type]
    with pytest.raises(ValueValidationError) as store_free:
        offline.validate(["not", "an", "object"])
    assert str(live.value) == str(store_free.value)


async def test_validate_record_undeclared_raises(svc: StatesService) -> None:
    with pytest.raises(RecordOutOfReachError):
        await svc.validate_record("nope", {"n": 1})


async def test_validate_record_501_when_off(svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> None:
    set_states_service_gate(monkeypatch, configured=False)
    with pytest.raises(StatesNotConfiguredError):
        await svc.validate_record("alerts", {"n": 1})


async def test_check_records_returns_only_misfits_with_a_checked_count(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    store: FakeStatesStore = svc._store  # type: ignore[assignment]
    # Two records seeded directly (bypassing the write-time check): one fits, one does not.
    store.records[("alerts", "agent", "a", "thread", "t1")] = {"n": 1}
    store.records[("alerts", "agent", "a", "thread", "t2")] = {"n": "bad"}
    page = await svc.check_records("alerts")
    assert page.checked == 2  # every record on the page was checked
    assert [item.subject.key for item in page.items] == ["t2"]  # only the misfit is listed
    assert any(r.path == "$.n" for r in page.items[0].reasons)
    assert page.held == []


async def test_check_records_filters_by_kind(svc: StatesService) -> None:
    await svc.put_declaration(
        StateDeclaration(
            name="alerts",
            schema={"type": "object", "properties": {"n": {"type": "integer"}}},
            subject_kinds=["thread", "person"],
            default_subject_kind="thread",
        )
    )
    store: FakeStatesStore = svc._store  # type: ignore[assignment]
    store.records[("alerts", "agent", "a", "thread", "t1")] = {"n": "bad"}
    store.records[("alerts", "agent", "a", "person", "p1")] = {"n": "bad"}
    page = await svc.check_records("alerts", kind="person")
    assert page.checked == 1
    assert [item.subject.kind for item in page.items] == ["person"]


async def test_check_records_pages_with_a_next_cursor(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    store: FakeStatesStore = svc._store  # type: ignore[assignment]
    store.records[("alerts", "agent", "a", "thread", "t1")] = {"n": "bad"}
    store.records[("alerts", "agent", "a", "thread", "t2")] = {"n": "bad"}
    page = await svc.check_records("alerts", limit=1)
    assert page.checked == 1
    assert page.next_cursor is not None  # a full page hands back a cursor


async def test_check_records_undeclared_raises(svc: StatesService) -> None:
    with pytest.raises(RecordOutOfReachError):
        await svc.check_records("nope")


async def test_check_records_501_when_off(svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> None:
    set_states_service_gate(monkeypatch, configured=False)
    with pytest.raises(StatesNotConfiguredError):
        await svc.check_records("alerts")


async def test_prune_expired_reports_counts(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    store: FakeStatesStore = svc._store  # type: ignore[assignment]
    store.records[("alerts", "agent", "a", "thread", "t1")] = {"n": 1}
    result = await svc.prune_expired()
    assert result.pruned == {"alerts": 2}
    assert result.held == []


async def test_prune_expired_also_sweeps_the_op_ledger(svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.states.service import records as records_mod

    monkeypatch.setattr(records_mod, "store_settings_retention", lambda: 30)
    store: FakeStatesStore = svc._store  # type: ignore[assignment]
    store.op_ledger_stale = 4
    await svc.prune_expired()
    # The state-retention sweep prunes the op ledger by age, with the op window.
    assert store.prune_ops_days == 30


async def test_prune_expired_refuses_a_misconfigured_default(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_skeleton.states.service import records as records_mod

    monkeypatch.setattr(records_mod, "store_settings_default_retention", lambda: 0)
    with pytest.raises(ValueValidationError, match="DEFAULT_RETENTION_DAYS"):
        await svc.prune_expired()


def _set_op(field: str, value: object) -> dict[str, object]:
    return {"op": "set", "path": [field], "value": value}


async def test_apply_batch_empty_returns_empty_without_opening_a_transaction(svc: StatesService) -> None:
    store: FakeStatesStore = svc._store  # type: ignore[assignment]
    with counted_begins(store) as begins:
        results = await svc.apply_batch([])
    assert results == []
    assert len(begins) == 0


async def test_apply_batch_applies_every_item_in_one_transaction(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    store: FakeStatesStore = svc._store  # type: ignore[assignment]
    writes = [
        StateBatchWrite(state="alerts", subject=_subject(key="t1"), ops=[_set_op("n", 1)], origin=_ORIGIN),
        StateBatchWrite(state="alerts", subject=_subject(key="t2"), ops=[_set_op("n", 2)], origin=_ORIGIN),
        StateBatchWrite(state="alerts", subject=_subject(key="t3"), ops=[_set_op("n", 3)], origin=_ORIGIN),
    ]
    with counted_begins(store) as begins:
        results = await svc.apply_batch(writes)
    assert len(begins) == 1  # one store.begin — one transaction for the whole set
    assert len(results) == 3
    assert [r.applied for r in results] == [True, True, True]
    assert store.records[("alerts", "agent", "a", "thread", "t1")] == {"n": 1}
    assert store.records[("alerts", "agent", "a", "thread", "t3")] == {"n": 3}


async def test_apply_batch_returns_results_in_input_order_while_applying_sorted(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    store: FakeStatesStore = svc._store  # type: ignore[assignment]
    first = WriteOrigin(consumer="zzz")
    second = WriteOrigin(consumer="aaa")
    # Input order is (key "zzz", key "aaa"); the (state, subject) sort applies "aaa" FIRST,
    # yet the returned results stay in input order.
    writes = [
        StateBatchWrite(state="alerts", subject=_subject(key="zzz"), ops=[_set_op("n", 9)], origin=first),
        StateBatchWrite(state="alerts", subject=_subject(key="aaa"), ops=[_set_op("n", 1)], origin=second),
    ]
    results = await svc.apply_batch(writes)
    assert [r.data for r in results] == [{"n": 9}, {"n": 1}]  # input order preserved
    assert [o.consumer for o in store.applied_origins] == ["aaa", "zzz"]  # applied sorted: "aaa" before "zzz"


async def test_apply_batch_rolls_the_whole_batch_back_when_an_item_raises(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    store: FakeStatesStore = svc._store  # type: ignore[assignment]
    writes = [
        StateBatchWrite(state="alerts", subject=_subject(key="t1"), ops=[_set_op("n", 1)], origin=_ORIGIN),
        StateBatchWrite(
            state="alerts", subject=_subject(key="t2"), ops=[{"op": "bogus", "path": ["n"]}], origin=_ORIGIN
        ),
    ]
    with pytest.raises(InvalidPathError):
        await svc.apply_batch(writes)
    # The first item's write rolled back with the transaction — nothing partial survives.
    assert ("alerts", "agent", "a", "thread", "t1") not in store.records
    assert ("alerts", "agent", "a", "thread", "t2") not in store.records


async def test_the_history_names_the_message_a_write_answered(pg_svc: StatesService) -> None:
    await pg_svc.put_declaration(_STATE)
    turn = StateContext(
        door="api:conversations-messages",
        candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={}),
        thread="t1",
        turn_id="turn-1",
        inbound_id="message-1",
    )
    with state_context(turn):
        await pg_svc.replace("alerts", _subject(), {"n": 1}, origin=_ORIGIN)
        await pg_svc.merge("alerts", _subject(), {"n": 2}, origin=_ORIGIN)
        async with pg_svc.open_unit() as unit:
            await pg_svc.merge("alerts", _subject(), {"n": 3}, origin=_ORIGIN)
            await unit.commit()
    await pg_svc.merge("alerts", _subject(), {"n": 4}, origin=_ORIGIN)
    page = await pg_svc.writes("alerts", _subject(), limit=10, cursor=None)
    assert [entry.origin.inbound_id for entry in page.items] == [None, "message-1", "message-1", "message-1"]


@pytest.mark.parametrize("door", ["replace", "merge"])
async def test_a_write_answers_its_record_though_it_is_erased_right_after(
    pg_svc: StatesService, states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    await pg_svc.put_declaration(_STATE)
    store = pg_svc._store
    begin = store.begin

    @asynccontextmanager
    async def _erased_after() -> AsyncIterator[Any]:
        async with begin() as conn:
            yield conn
        states_pg.records.clear()

    def _erasing(write: Any) -> Any:
        async def _write(*args: Any, **kwargs: Any) -> Any:
            answer = await write(*args, **kwargs)
            if kwargs.get("conn") is None:
                states_pg.records.clear()
            return answer

        return _write

    monkeypatch.setattr(store, "begin", _erased_after)
    monkeypatch.setattr(store, "replace", _erasing(store.replace))
    monkeypatch.setattr(store, "apply_ops", _erasing(store.apply_ops))
    view = await getattr(pg_svc, door)("alerts", _subject(), {"n": 5}, origin=_ORIGIN)
    assert view.data == {"n": 5}
    assert view.seq > 0
    assert states_pg.records == {}


async def test_check_records_takes_the_schema_standing_after_its_wait(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    await svc.put_declaration(_STATE)
    await svc.replace("alerts", _subject(), {"n": 1}, origin=_ORIGIN)
    drain = records_mod.drain_state

    async def _redeclared_meanwhile(*args: Any, **kwargs: Any) -> Any:
        held = await drain(*args, **kwargs)
        monkeypatch.setattr(records_mod, "drain_state", drain)
        row = svc._store.declarations["alerts"]  # type: ignore[attr-defined]
        narrowed = {"type": "object", "properties": {"n": {"type": "string"}}}
        row.update(schema=narrowed, effective_schema=narrowed)
        svc._store._bump("alerts")  # type: ignore[attr-defined]
        return held

    monkeypatch.setattr(records_mod, "drain_state", _redeclared_meanwhile)
    page = await svc.check_records("alerts", kind=None, limit=10, cursor=None)
    assert [item.subject.key for item in page.items] == ["t1"]
