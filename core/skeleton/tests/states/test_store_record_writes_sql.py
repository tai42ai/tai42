"""The record write SQL — replace, ``apply_ops`` (op-id ledger, guards, ``_trace`` stamping,
composing-shape refusal, the version-gated attachments cache, the UPDATE+write CTE), RTBF
erase, and subject fold — driven against the in-memory fake Postgres (the ``states_pg``/``store``
fixtures in ``conftest``).
"""

from __future__ import annotations

import pytest
from tai42_contract.conversations import ConversationTargetKind
from tai42_contract.states.errors import (
    RegimeViolationError,
    StateNotFoundError,
    SubjectFoldError,
    ValueValidationError,
)
from tai42_contract.states.models import CompletedOrigin, StateSubject

from tai42_skeleton.states.service.catalog import CatalogSnapshot
from tai42_skeleton.states.store import PostgresStatesStore

from .conftest import FakeStatesPg
from .guarded_writes import guarded
from .owned_rows import STATE_OWNERSHIP

_ORIGIN = CompletedOrigin(
    consumer="state_apply",
    meta={"source": "s1"},
    run_id="r1",
    door="api:conversations-messages",
    actor="alice",
    turn_id="t1",
    inbound_id="i1",
)


async def _admit(subject_kinds, canonical):
    """A permissive in-txn subject check — these SQL tests isolate the store, not admission."""
    return None


def _subj(key="t1", kind="thread", tk: ConversationTargetKind = "agent", tn="a"):
    return StateSubject(target_kind=tk, target_name=tn, kind=kind, key=key)


async def test_replace_writes_record_and_provenance(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    data, seq = await store.replace(
        "alerts", _subj(), {"n": 1}, origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit
    )
    assert data == {"n": 1}
    assert seq > 0
    assert len(states_pg.writes) == 1
    w = states_pg.writes[0]
    assert w["door"] == "api:conversations-messages"
    assert w["actor"] == "alice"
    assert w["paths"] == [[]]
    assert w["op_id"] is None


async def test_replace_undeclared_raises(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    with pytest.raises(StateNotFoundError):
        await store.replace("nope", _subj(), {"n": 1}, origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit)


async def test_replace_admits_the_subject_under_the_locked_declaration(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    """The subject check runs with the locked row's kinds, and a refusal writes nothing."""
    states_pg.seed_declaration("alerts", subject_kinds=["case"], default_subject_kind="case")
    seen: list[list[str]] = []

    async def refuse(subject_kinds: list[str], canonical: StateSubject) -> None:
        seen.append(subject_kinds)
        raise RuntimeError("subject refused")

    with pytest.raises(RuntimeError, match="subject refused"):
        await store.replace(
            "alerts", _subj(), {"n": 1}, origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=refuse
        )
    assert seen == [["case"]]
    assert not states_pg.records
    assert not states_pg.writes


async def test_apply_ops_applies_and_records_touched_paths(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    applied, data, seq, skipped = await store.apply_ops(
        "alerts",
        _subj(),
        [{"op": "set", "path": ["n"], "value": 5}],
        op_id=None,
        origin=_ORIGIN,
        catalog=catalog,
        validate_subject_in_txn=_admit,
    )
    assert applied is True
    assert data == {"n": 5}
    assert seq is not None
    assert skipped == []
    assert states_pg.writes[-1]["paths"] == [["n"]]


def _op_ids(pg: FakeStatesPg) -> list[str]:
    """The op-ids the ledger holds, oldest first."""
    return [key[-1] for key in pg.applied_ops]


async def test_apply_ops_op_id_ledger_and_replay(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    op = [{"op": "set", "path": ["n"], "value": 1}]
    first = await store.apply_ops(
        "alerts", _subj(), op, op_id="op-1", origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit
    )
    assert first[0] is True
    assert _op_ids(states_pg) == ["op-1"]
    replay = await store.apply_ops(
        "alerts", _subj(), op, op_id="op-1", origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit
    )
    assert replay == (False, None, None, [])
    # only the first apply wrote a record-changing row
    assert len([w for w in states_pg.writes if w["op_id"] == "op-1"]) == 1


async def test_apply_ops_guard_skips_and_deletes_fresh_record(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    applied, data, seq, skipped = await store.apply_ops(
        "alerts",
        _subj(),
        [{"op": "set", "path": ["n"], "value": 5, "guard": {"path": ["n"], "expected": 99}}],
        op_id=None,
        origin=_ORIGIN,
        catalog=catalog,
        validate_subject_in_txn=_admit,
    )
    assert applied is True
    assert data is None  # the freshly-inserted empty record was rolled back out
    assert seq is None
    assert len(skipped) == 1
    assert (await store.read_record_view("alerts", _subj()))["data"] is None


async def test_apply_ops_guard_pass_on_existing_record(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    applied, data, _seq, skipped = await store.apply_ops(
        "alerts",
        _subj(),
        [{"op": "set", "path": ["n"], "value": 2, "guard": {"path": ["n"], "expected": 1}}],
        op_id=None,
        origin=_ORIGIN,
        catalog=catalog,
        validate_subject_in_txn=_admit,
    )
    assert applied is True
    assert data == {"n": 2}
    assert skipped == []


async def test_apply_ops_all_guards_skip_on_existing_keeps_record(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    applied, data, seq, skipped = await store.apply_ops(
        "alerts",
        _subj(),
        [{"op": "set", "path": ["n"], "value": 2, "guard": {"path": ["n"], "expected": 99}}],
        op_id=None,
        origin=_ORIGIN,
        catalog=catalog,
        validate_subject_in_txn=_admit,
    )
    assert applied is True
    assert data == {"n": 1}  # the existing record is untouched, not deleted
    assert seq is not None
    assert len(skipped) == 1


async def test_apply_ops_stamps_trace_under_traced_attach(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.templates["m"] = {
        "name": "m",
        "body": {"kind": "state-template", "name": "m", "schema": {"type": "object"}, "trace": {"enabled": True}},
        "shipped_hash": None,
        "updated_at": states_pg.tick(),
        "version": 1,
    }
    states_pg.attachments[("alerts", "m")] = {
        "state": "alerts",
        "template": "m",
        "path": ["a"],
        "parameters": {},
        "declarations": {},
        "updated_at": states_pg.tick(),
    }
    applied, data, _seq, _sk = await store.apply_ops(
        "alerts",
        _subj(),
        [{"op": "set_by_key", "path": ["a", "items"], "key_field": "id", "value": {"id": 1}}],
        op_id=None,
        origin=_ORIGIN,
        catalog=catalog,
        validate_subject_in_txn=_admit,
    )
    assert applied is True
    assert data is not None
    trace = data["a"]["items"][0]["_trace"]
    assert set(trace) == {"meta", "run", "turn", "inbound", "at"}
    assert trace["meta"] == {"source": "s1"}
    assert trace["run"] == "r1"
    assert isinstance(trace["at"], str)


async def test_apply_ops_refuses_composing_shape_before_ledger(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.templates["m"] = {
        "name": "m",
        "body": {
            "kind": "state-template",
            "name": "m",
            "schema": {"type": "object"},
            "regimes": [{"path": ["items"], "regime": "composing"}],
        },
        "shipped_hash": None,
        "updated_at": states_pg.tick(),
        "version": 1,
    }
    states_pg.attachments[("alerts", "m")] = {
        "state": "alerts",
        "template": "m",
        "path": ["a"],
        "parameters": {},
        "declarations": {},
        "updated_at": states_pg.tick(),
    }
    with pytest.raises(RegimeViolationError):
        await store.apply_ops(
            "alerts",
            _subj(),
            [{"op": "set", "path": ["a", "items"], "value": []}],
            op_id="op-x",
            origin=_ORIGIN,
            catalog=catalog,
            validate_subject_in_txn=_admit,
        )
    assert _op_ids(states_pg) == []  # the shape refusal precedes the ledger insert


async def test_apply_ops_undeclared_raises(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    with pytest.raises(StateNotFoundError):
        await store.apply_ops(
            "nope",
            _subj(),
            [{"op": "set", "path": ["n"], "value": 1}],
            op_id=None,
            origin=_ORIGIN,
            catalog=catalog,
            validate_subject_in_txn=_admit,
        )


async def test_apply_ops_does_not_prune_the_op_ledger(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    from datetime import timedelta

    states_pg.seed_declaration("alerts")
    states_pg.applied_ops[("alerts", "agent", "a", "thread", "t1", "stale")] = states_pg.now() - timedelta(days=40)
    await store.apply_ops(
        "alerts",
        _subj(),
        [{"op": "set", "path": ["n"], "value": 1}],
        op_id="fresh",
        origin=_ORIGIN,
        catalog=catalog,
        validate_subject_in_txn=_admit,
    )
    # The write path never prunes: the op ledger's retention is the state-retention sweep's job.
    assert _op_ids(states_pg) == ["stale", "fresh"]
    assert not any("state_applied_ops" in sql and "DELETE" in sql for sql, _ in states_pg.executed)


async def test_apply_ops_round_trip_count_cold_then_warm(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    ops = [{"op": "set", "path": ["n"], "value": 1}]

    before = len(states_pg.executed)
    await store.apply_ops(
        "alerts", _subj(), ops, op_id="a", origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit
    )
    cold = len(states_pg.executed) - before
    # cold path: FOR SHARE decl (version + kinds), the entry miss (effective schema + the
    # attachments JOIN), alias resolve, op-ledger insert, record upsert-lock, and the UPDATE+write CTE.
    assert cold == 7

    before = len(states_pg.executed)
    await store.apply_ops(
        "alerts", _subj(), ops, op_id="b", origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit
    )
    warm = len(states_pg.executed) - before
    # warm path serves the entry at the unchanged version: no effective-schema read, no JOIN.
    assert warm == 5


async def test_apply_ops_entry_serves_the_warm_composition(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    ops = [{"op": "set", "path": ["n"], "value": 1}]

    def _joins() -> int:
        return sum(1 for sql, _ in states_pg.executed if "JOIN state_templates" in sql)

    await store.apply_ops(
        "alerts", _subj(), ops, op_id="a", origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit
    )
    assert _joins() == 1  # cold miss reads the composition
    await store.apply_ops(
        "alerts", _subj(), ops, op_id="b", origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit
    )
    assert _joins() == 1  # warm hit — no second JOIN


def _joins(pg: FakeStatesPg) -> int:
    return sum(1 for sql, _ in pg.executed if "JOIN state_templates" in sql)


async def _apply_once(store: PostgresStatesStore, catalog: CatalogSnapshot, op_id: str) -> None:
    await store.apply_ops(
        "alerts",
        _subj(),
        [{"op": "set", "path": ["n"], "value": 1}],
        op_id=op_id,
        origin=_ORIGIN,
        catalog=catalog,
        validate_subject_in_txn=_admit,
    )


def _seed_template(pg: FakeStatesPg, name: str = "m") -> None:
    pg.templates[name] = {
        "name": name,
        "body": {"kind": "state-template", "name": name, "schema": {"type": "object"}},
        "shipped_hash": None,
        "updated_at": pg.tick(),
        "version": 1,
    }


_EFF = {"type": "object"}


async def test_entry_reloads_after_attach(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    _seed_template(states_pg)
    await _apply_once(store, catalog, "a")
    assert _joins(states_pg) == 1
    await guarded(store, store.upsert_attachment, "alerts", "m", ["a"], {}, {}, template_id="m", effective_schema=_EFF)
    await _apply_once(store, catalog, "b")
    assert _joins(states_pg) == 2  # attach bumped the version → entry miss


async def test_entry_reloads_after_update_attachment_declarations(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    _seed_template(states_pg)
    await guarded(store, store.upsert_attachment, "alerts", "m", ["a"], {}, {}, template_id="m", effective_schema=_EFF)
    await _apply_once(store, catalog, "a")
    joins = _joins(states_pg)
    await guarded(store, store.update_attachment_declarations, "alerts", "m", {"x": 1}, effective_schema=_EFF)
    await _apply_once(store, catalog, "b")
    assert _joins(states_pg) == joins + 1


async def test_entry_reloads_after_template_body_replace(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    # A template-body replace changes each attached state's effective schema and no attachment row.
    states_pg.seed_declaration("alerts")
    _seed_template(states_pg)
    await guarded(store, store.upsert_attachment, "alerts", "m", ["a"], {}, {}, template_id="m", effective_schema=_EFF)
    await _apply_once(store, catalog, "a")
    joins = _joins(states_pg)
    await guarded(store, None, "alerts", effective_schema=_EFF)
    await _apply_once(store, catalog, "b")
    assert _joins(states_pg) == joins + 1


async def test_entry_reloads_after_detach(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    _seed_template(states_pg)
    await guarded(store, store.upsert_attachment, "alerts", "m", ["a"], {}, {}, template_id="m", effective_schema=_EFF)
    await _apply_once(store, catalog, "a")
    joins = _joins(states_pg)
    await guarded(store, store.delete_attachment, "alerts", "m", effective_schema=_EFF)
    await _apply_once(store, catalog, "b")
    assert _joins(states_pg) == joins + 1


async def test_entry_reloads_after_declaration_upsert(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    await _apply_once(store, catalog, "a")
    joins = _joins(states_pg)
    await store.upsert_declaration(
        "alerts", "", {"type": "object"}, ["thread"], "thread", None, ownership=STATE_OWNERSHIP
    )
    await _apply_once(store, catalog, "b")
    assert _joins(states_pg) == joins + 1


async def test_apply_ops_schema_failure_rolls_back_write_and_ledger(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    strict = {"type": "object", "properties": {"n": {"type": "integer"}}, "additionalProperties": False}
    states_pg.seed_declaration("alerts", schema=strict, effective_schema=strict)
    with pytest.raises(ValueValidationError):
        await store.apply_ops(
            "alerts",
            _subj(),
            [{"op": "set", "path": ["bad"], "value": 1}],
            op_id="op-z",
            origin=_ORIGIN,
            catalog=catalog,
            validate_subject_in_txn=_admit,
        )
    # The whole transaction rolled back: no op-ledger row, no write row, no record.
    assert _op_ids(states_pg) == []
    assert states_pg.writes == []
    assert (await store.read_record_view("alerts", _subj()))["data"] is None


async def test_erase_declared_is_alias_aware_and_audited(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.seed_record("alerts", "agent", "a", "thread", "new", {"n": 1})
    states_pg.aliases[("alerts", "agent", "a", "thread", "old")] = {
        "state": "alerts",
        "target_kind": "agent",
        "target_name": "a",
        "alias_kind": "thread",
        "alias_key": "old",
        "canonical_kind": "thread",
        "canonical_key": "new",
        "mode": "switch",
    }
    await store.erase_subject("alerts", _subj(key="old"), origin=_ORIGIN)
    assert (await store.read_record_view("alerts", _subj(key="new")))["data"] is None
    assert states_pg.aliases == {}  # the alias pointing at the survivor died with it
    assert len(states_pg.writes) == 1
    assert states_pg.writes[0]["paths"] == [[]]


async def test_erase_idempotent_no_write_when_absent(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    await store.erase_subject("alerts", _subj(), origin=_ORIGIN)
    assert states_pg.writes == []  # nothing deleted → no ledger row


async def test_erase_undeclared_plain_delete(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_record("orphan", "agent", "a", "thread", "t1", {"n": 1})
    await store.erase_subject("orphan", _subj(), origin=_ORIGIN)
    assert states_pg.records == {}
    assert states_pg.writes == []


async def test_clear_subject_erases_across_every_state_with_aliases_and_audit(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.seed_declaration("notes")
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    states_pg.seed_record("notes", "agent", "a", "thread", "t1", {"n": 2})
    # A fold in one state left an alias pointing at the subject's canonical record.
    states_pg.aliases[("alerts", "agent", "a", "thread", "old")] = {
        "state": "alerts",
        "target_kind": "agent",
        "target_name": "a",
        "alias_kind": "thread",
        "alias_key": "old",
        "canonical_kind": "thread",
        "canonical_key": "t1",
        "mode": "switch",
    }

    erased = await store.clear_subject(_subj(key="t1"), origin=_ORIGIN)

    assert erased == 2  # the record in EACH state
    assert (await store.read_record_view("alerts", _subj(key="t1")))["data"] is None
    assert (await store.read_record_view("notes", _subj(key="t1")))["data"] is None
    assert states_pg.aliases == {}  # the alias pointing at the erased survivor died with it
    assert sorted(w["state"] for w in states_pg.writes) == ["alerts", "notes"]  # one RTBF audit per erased state
    assert all(w["paths"] == [[]] for w in states_pg.writes)


async def test_clear_subject_leaves_a_different_subject_or_target_untouched(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    states_pg.seed_record("alerts", "agent", "a", "thread", "t2", {"n": 2})  # a different key
    states_pg.seed_record("alerts", "agent", "b", "thread", "t1", {"n": 3})  # a different target_name
    states_pg.seed_record("alerts", "agent", "a", "person", "t1", {"n": 4})  # a different subject kind

    erased = await store.clear_subject(_subj(key="t1"), origin=_ORIGIN)

    assert erased == 1
    assert (await store.read_record_view("alerts", _subj(key="t1")))["data"] is None
    assert (await store.read_record_view("alerts", _subj(key="t2")))["data"] == {"n": 2}
    assert (await store.read_record_view("alerts", _subj(key="t1", tn="b")))["data"] == {"n": 3}
    assert (await store.read_record_view("alerts", _subj(key="t1", kind="person")))["data"] == {"n": 4}


async def test_clear_subject_idempotent_returns_zero_when_absent(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    states_pg.seed_declaration("alerts")
    assert await store.clear_subject(_subj(key="gone"), origin=_ORIGIN) == 0
    assert states_pg.writes == []  # nothing deleted → no ledger row


async def test_clear_subject_erases_an_undeclared_state_without_audit(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    states_pg.seed_record("orphan", "agent", "a", "thread", "t1", {"n": 1})
    erased = await store.clear_subject(_subj(key="t1"), origin=_ORIGIN)
    assert erased == 1
    assert states_pg.records == {}
    assert states_pg.writes == []  # undeclared state → plain delete, no audit


async def test_fold_switch_lands_old_key_on_survivor(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    s1, s2 = _subj(key="old"), _subj(key="new")
    await store.replace("alerts", s2, {"n": 2}, origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit)
    await store.replace("alerts", s1, {"n": 1}, origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit)
    report = await store.fold_subject(
        "alerts", s1, s2, "switch", origin=_ORIGIN, catalog=catalog, validate_subjects_in_txn=_admit
    )
    assert report["already"] is False
    assert (await store.read_record_view("alerts", s1))["data"] == {"n": 2}  # old key resolves to survivor
    assert ("alerts", "agent", "a", "thread", "old") in states_pg.aliases


async def test_fold_merge_moves_absent_members(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration(
        "alerts", schema={"type": "object", "properties": {"x": {"type": "string"}, "y": {"type": "string"}}}
    )
    s1, s2 = _subj(key="old"), _subj(key="new")
    await store.replace(
        "alerts",
        s1,
        {"x": "from-old", "y": "old-loses"},
        origin=_ORIGIN,
        catalog=catalog,
        validate_subject_in_txn=_admit,
    )
    await store.replace(
        "alerts", s2, {"y": "new-wins"}, origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit
    )
    report = await store.fold_subject(
        "alerts", s1, s2, "merge", origin=_ORIGIN, catalog=catalog, validate_subjects_in_txn=_admit
    )
    assert report["merged_members"] == ["x"]
    assert (await store.read_record_view("alerts", s2))["data"] == {"x": "from-old", "y": "new-wins"}


async def test_fold_merge_without_source_record(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    s1, s2 = _subj(key="old"), _subj(key="new")
    await store.replace("alerts", s2, {"n": 2}, origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit)
    report = await store.fold_subject(
        "alerts", s1, s2, "merge", origin=_ORIGIN, catalog=catalog, validate_subjects_in_txn=_admit
    )
    assert report["merged_members"] == []
    assert ("alerts", "agent", "a", "thread", "old") in states_pg.aliases


async def test_fold_already_folded_is_noop(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    s1, s2 = _subj(key="old"), _subj(key="new")
    await store.replace("alerts", s2, {"n": 2}, origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit)
    await store.replace("alerts", s1, {"n": 1}, origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit)
    await store.fold_subject(
        "alerts", s1, s2, "switch", origin=_ORIGIN, catalog=catalog, validate_subjects_in_txn=_admit
    )
    again = await store.fold_subject(
        "alerts", s1, s2, "switch", origin=_ORIGIN, catalog=catalog, validate_subjects_in_txn=_admit
    )
    assert again["already"] is True


async def test_fold_into_conflicting_canonical_forks_identity(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    s1, s2, s3 = _subj(key="old"), _subj(key="new"), _subj(key="other")
    await store.replace("alerts", s2, {"n": 2}, origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit)
    await store.replace("alerts", s1, {"n": 1}, origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit)
    await store.fold_subject(
        "alerts", s1, s2, "switch", origin=_ORIGIN, catalog=catalog, validate_subjects_in_txn=_admit
    )
    with pytest.raises(SubjectFoldError, match="would fork its identity"):
        await store.fold_subject(
            "alerts", s1, s3, "switch", origin=_ORIGIN, catalog=catalog, validate_subjects_in_txn=_admit
        )


async def test_fold_into_self_refused(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    with pytest.raises(SubjectFoldError, match="into itself"):
        await store.fold_subject(
            "alerts",
            _subj(key="x"),
            _subj(key="x"),
            "switch",
            origin=_ORIGIN,
            catalog=catalog,
            validate_subjects_in_txn=_admit,
        )


async def test_fold_across_targets_refused(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    with pytest.raises(SubjectFoldError, match="cannot fold across targets"):
        await store.fold_subject(
            "alerts",
            _subj(tn="a"),
            _subj(tn="b"),
            "switch",
            origin=_ORIGIN,
            catalog=catalog,
            validate_subjects_in_txn=_admit,
        )


async def test_fold_undeclared_raises(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    with pytest.raises(StateNotFoundError):
        await store.fold_subject(
            "nope",
            _subj(key="a"),
            _subj(key="b"),
            "switch",
            origin=_ORIGIN,
            catalog=catalog,
            validate_subjects_in_txn=_admit,
        )


async def test_fold_merge_invalid_document_refused(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration(
        "alerts",
        schema={"type": "object", "properties": {"x": {"type": "string"}}},
        effective_schema={"type": "object", "properties": {"x": {"type": "string"}}, "additionalProperties": False},
    )
    s1, s2 = _subj(key="old"), _subj(key="new")
    states_pg.seed_record("alerts", "agent", "a", "thread", "old", {"bad": "member"})
    states_pg.seed_record("alerts", "agent", "a", "thread", "new", {"x": "ok"})
    with pytest.raises(SubjectFoldError, match="would leave an invalid document"):
        await store.fold_subject(
            "alerts", s1, s2, "merge", origin=_ORIGIN, catalog=catalog, validate_subjects_in_txn=_admit
        )


def _alias(state: str, old: str, new: str) -> tuple[tuple[str, str, str, str, str], dict[str, str]]:
    key = (state, "agent", "a", "thread", old)
    return key, {
        "state": state,
        "target_kind": "agent",
        "target_name": "a",
        "alias_kind": "thread",
        "alias_key": old,
        "canonical_kind": "thread",
        "canonical_key": new,
        "mode": "switch",
    }


async def test_every_write_carries_the_message_it_answers(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    await store.replace("alerts", _subj(), {"n": 1}, origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit)
    await _apply_once(store, catalog, "op-1")
    assert [w.get("inbound_id") for w in states_pg.writes] == ["i1", "i1"]


async def test_an_op_id_applies_once_on_each_subject_of_each_state(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    for state in ("alerts", "notes"):
        states_pg.seed_declaration(state)
    writes = [("alerts", "t1"), ("notes", "t1"), ("alerts", "t2"), ("alerts", "t1")]
    applied = []
    for state, key in writes:
        result = await store.apply_ops(
            state,
            _subj(key=key),
            [{"op": "set", "path": ["n"], "value": 1}],
            op_id="same",
            origin=_ORIGIN,
            catalog=catalog,
            validate_subject_in_txn=_admit,
        )
        applied.append(result[0])
    assert applied == [True, True, True, False]


async def test_a_repeated_op_id_after_a_merge_is_still_a_repeat(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")

    async def add(key: str) -> bool:
        op = {"op": "set", "path": ["n"], "value": 1}
        return (
            await store.apply_ops(
                "alerts",
                _subj(key=key),
                [op],
                op_id="same",
                origin=_ORIGIN,
                catalog=catalog,
                validate_subject_in_txn=_admit,
            )
        )[0]

    assert await add("old")
    await store.fold_subject(
        "alerts",
        _subj(key="old"),
        _subj(key="new"),
        "merge",
        origin=_ORIGIN,
        catalog=catalog,
        validate_subjects_in_txn=_admit,
    )
    assert [await add("old"), await add("new")] == [False, False]


async def test_a_repeated_op_id_leaves_no_record_where_there_is_none(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    await _apply_once(store, catalog, "op-1")
    await store.erase_subject("alerts", _subj(), origin=_ORIGIN)
    await _apply_once(store, catalog, "op-1")
    assert states_pg.records == {}


@pytest.mark.parametrize("declared", [True, False])
async def test_clear_subject_drops_the_links_to_a_survivor_with_no_record(
    states_pg: FakeStatesPg, store: PostgresStatesStore, declared: bool
) -> None:
    if declared:
        states_pg.seed_declaration("alerts")
    for old, new in (("old", "t1"), ("other", "t2")):
        key, row = _alias("alerts", old, new)
        states_pg.aliases[key] = row
    assert await store.clear_subject(_subj(key="t1"), origin=_ORIGIN) == 0
    assert [key[-1] for key in states_pg.aliases] == ["other"]
    assert states_pg.writes == []
