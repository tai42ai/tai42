"""The backup restore SQL (records validated-and-audited, aliases upserted) and the retention
sweep SQL (op-ledger prune, per-state/default expired-record prune) — driven against the
in-memory fake Postgres (the ``states_pg``/``store`` fixtures in ``conftest``).
"""

from __future__ import annotations

import pytest
from tai42_contract.conversations import ConversationTargetKind
from tai42_contract.states.errors import StateNotFoundError, ValueValidationError
from tai42_contract.states.models import MAX_RETENTION_DAYS, CompletedOrigin, StateSubject

from tai42_skeleton.states.service.catalog import CatalogSnapshot
from tai42_skeleton.states.store.store import PostgresStatesStore

from .conftest import FakeStatesPg

_ORIGIN = CompletedOrigin(
    consumer="state_apply",
    meta={"source": "s1"},
    run_id="r1",
    door="api:conversations-messages",
    actor="alice",
    turn_id="t1",
    inbound_id="i1",
)


def _ok(schema, doc):
    """A permissive document validator — the SQL tests isolate the store, not the schema."""
    return None


async def _admit_persons(subjects: list[StateSubject]) -> None:
    """A permissive person admission — the SQL tests isolate the store, not the person registry."""
    return None


def _subj(key="t1", kind="thread", tk: ConversationTargetKind = "agent", tn="a"):
    return StateSubject(target_kind=tk, target_name=tn, kind=kind, key=key)


async def test_restore_records_validates_and_audits(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    rows = [
        {"target_kind": "agent", "target_name": "a", "subject_kind": "thread", "subject_key": "t1", "data": {"n": 1}},
        {"target_kind": "agent", "target_name": "a", "subject_kind": "thread", "subject_key": "t2", "data": {"n": 2}},
    ]
    outcome = await store.restore_records(
        "alerts", rows, origin=_ORIGIN, catalog=catalog, admit_persons_in_txn=_admit_persons, overwrite=True
    )
    assert outcome.skipped == 0
    assert (await store.read_record_view("alerts", _subj(key="t1")))["data"] == {"n": 1}
    assert len([w for w in states_pg.writes if w["paths"] == [[]]]) == 2


async def test_restore_records_overwrite_replaces_a_stored_record(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    row = {"target_kind": "agent", "target_name": "a", "subject_kind": "thread", "subject_key": "t1", "data": {"n": 1}}
    await store.restore_records(
        "alerts", [row], origin=_ORIGIN, catalog=catalog, admit_persons_in_txn=_admit_persons, overwrite=True
    )
    outcome = await store.restore_records(
        "alerts",
        [{**row, "data": {"n": 9}}],
        origin=_ORIGIN,
        catalog=catalog,
        admit_persons_in_txn=_admit_persons,
        overwrite=True,
    )
    assert outcome.skipped == 0
    assert (await store.read_record_view("alerts", _subj(key="t1")))["data"] == {"n": 9}
    assert len([w for w in states_pg.writes if w["paths"] == [[]]]) == 2


async def test_restore_records_skip_leaves_a_stored_record_and_writes_no_ledger_row(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    row = {"target_kind": "agent", "target_name": "a", "subject_kind": "thread", "subject_key": "t1", "data": {"n": 1}}
    await store.restore_records(
        "alerts", [row], origin=_ORIGIN, catalog=catalog, admit_persons_in_txn=_admit_persons, overwrite=True
    )
    rows = [{**row, "data": {"n": 9}}, {**row, "subject_key": "t2", "data": {"n": 2}}]
    outcome = await store.restore_records(
        "alerts", rows, origin=_ORIGIN, catalog=catalog, admit_persons_in_txn=_admit_persons, overwrite=False
    )
    assert outcome.skipped == 1
    assert (await store.read_record_view("alerts", _subj(key="t1")))["data"] == {"n": 1}
    assert (await store.read_record_view("alerts", _subj(key="t2")))["data"] == {"n": 2}
    assert [w["subject_key"] for w in states_pg.writes if w["paths"] == [[]]] == ["t1", "t2"]


async def test_restore_records_skip_neither_validates_nor_writes_a_stored_record(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts", schema={"type": "object", "required": ["b"]})
    row = {"target_kind": "agent", "target_name": "a", "subject_kind": "thread", "subject_key": "t1", "data": {"b": 0}}
    await store.restore_records(
        "alerts", [row], origin=_ORIGIN, catalog=catalog, admit_persons_in_txn=_admit_persons, overwrite=True
    )
    rows = [{**row, "data": {"a": 1}}, {**row, "subject_key": "t2", "data": {"b": 2}}]
    outcome = await store.restore_records(
        "alerts", rows, origin=_ORIGIN, catalog=catalog, admit_persons_in_txn=_admit_persons, overwrite=False
    )
    assert outcome.skipped == 1
    assert (await store.read_record_view("alerts", _subj(key="t1")))["data"] == {"b": 0}
    assert (await store.read_record_view("alerts", _subj(key="t2")))["data"] == {"b": 2}


async def test_restore_records_refuses_an_invalid_new_row_and_writes_nothing(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts", schema={"type": "object", "required": ["b"]})
    row = {"target_kind": "agent", "target_name": "a", "subject_kind": "thread", "subject_key": "t1", "data": {"b": 1}}
    rows = [row, {**row, "subject_key": "t2", "data": {"a": 2}}]
    with pytest.raises(ValueValidationError):
        await store.restore_records(
            "alerts", rows, origin=_ORIGIN, catalog=catalog, admit_persons_in_txn=_admit_persons, overwrite=False
        )
    assert (await store.read_record_view("alerts", _subj(key="t1")))["data"] is None
    assert [w for w in states_pg.writes if w["paths"] == [[]]] == []


async def test_restore_records_undeclared_raises(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    with pytest.raises(StateNotFoundError):
        await store.restore_records(
            "nope", [], origin=_ORIGIN, catalog=catalog, admit_persons_in_txn=_admit_persons, overwrite=False
        )


def _link(old: str, new: str, *, kind: str = "thread") -> dict[str, str]:
    """The row merging ``old`` into ``new``."""
    return {
        "target_kind": "agent",
        "target_name": "a",
        "alias_kind": kind,
        "alias_key": old,
        "canonical_kind": kind,
        "canonical_key": new,
        "mode": "switch",
    }


def _links(pg: FakeStatesPg) -> dict[str, str]:
    """Every stored link of ``alerts``, merged name to the name it points at."""
    return {key[-1]: row["canonical_key"] for key, row in pg.aliases.items() if key[0] == "alerts"}


async def _restore_links(
    store: PostgresStatesStore, *rows: dict[str, str], overwrite: bool = True
) -> tuple[int, list[str]]:
    outcome = await store.restore_aliases(
        "alerts", list(rows), admit_persons_in_txn=_admit_persons, overwrite=overwrite
    )
    return outcome.skipped, outcome.refused


async def test_restore_aliases_overwrite_upserts(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    assert await _restore_links(store, _link("old", "new")) == (0, [])
    assert _links(states_pg) == {"old": "new"}
    # under overwrite a second restore of the same alias key replaces it, never errors
    assert await _restore_links(store, _link("old", "newer")) == (0, [])
    assert _links(states_pg) == {"old": "newer"}


async def test_restore_aliases_skip_leaves_a_stored_alias(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    await _restore_links(store, _link("old", "new"))
    rows = (_link("old", "newer"), _link("older", "new"))
    assert await _restore_links(store, *rows, overwrite=False) == (1, [])
    assert _links(states_pg) == {"old": "new", "older": "new"}


async def test_the_links_of_an_undeclared_state_are_refused(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    with pytest.raises(StateNotFoundError, match="no state declared as 'alerts'"):
        await _restore_links(store, _link("old", "new"))
    assert _links(states_pg) == {}


async def test_a_link_over_a_subject_with_its_own_record_is_refused_alone(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.seed_record("alerts", "agent", "a", "thread", "live", {"n": 1})
    skipped, refused = await _restore_links(store, _link("live", "new"), _link("old", "new"))
    assert skipped == 0
    assert len(refused) == 1
    assert "thread/live" in refused[0]
    assert "record of its own" in refused[0]
    assert _links(states_pg) == {"old": "new"}
    assert (await store.read_record_view("alerts", _subj(key="live")))["data"] == {"n": 1}


@pytest.mark.parametrize("rows", [("a b", "b c", "c d"), ("c d", "b c", "a b"), ("b c", "a b", "c d")])
async def test_a_chain_of_links_points_each_name_at_the_survivor(
    states_pg: FakeStatesPg, store: PostgresStatesStore, rows: tuple[str, ...]
) -> None:
    states_pg.seed_declaration("alerts")
    assert await _restore_links(store, *(_link(*row.split()) for row in rows)) == (0, [])
    assert _links(states_pg) == {"a": "d", "b": "d", "c": "d"}


@pytest.mark.parametrize("overwrite", [True, False])
async def test_a_stored_link_moves_on_when_the_restore_merges_what_it_points_at(
    states_pg: FakeStatesPg, store: PostgresStatesStore, overwrite: bool
) -> None:
    states_pg.seed_declaration("alerts")
    await _restore_links(store, _link("old", "mid"))
    assert await _restore_links(store, _link("mid", "new"), overwrite=overwrite) == (0, [])
    assert _links(states_pg) == {"old": "new", "mid": "new"}


async def test_a_link_that_would_point_a_subject_at_itself_is_refused_alone(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    states_pg.seed_declaration("alerts")
    skipped, refused = await _restore_links(store, _link("a", "b"), _link("b", "a"), _link("c", "c"), _link("d", "b"))
    assert (skipped, len(refused)) == (0, 2)
    assert all("itself" in line for line in refused)
    assert _links(states_pg) == {"a": "b", "d": "b"}


async def test_links_are_written_under_the_lock_a_merge_takes(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    states_pg.seed_declaration("alerts")
    await _restore_links(store, _link("old", "new"))
    first = states_pg.executed[0][0]
    assert "state_declarations" in first
    assert first.endswith("FOR UPDATE")


async def test_a_record_of_a_merged_subject_is_refused_alone(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")
    await _restore_links(store, _link("old", "new"))
    rows = [
        {"target_kind": "agent", "target_name": "a", "subject_kind": "thread", "subject_key": key, "data": {"n": n}}
        for key, n in (("old", 1), ("t2", 2))
    ]
    outcome = await store.restore_records(
        "alerts", rows, origin=_ORIGIN, catalog=catalog, admit_persons_in_txn=_admit_persons, overwrite=True
    )
    assert outcome.skipped == 0
    assert len(outcome.refused) == 1
    assert "thread/old" in outcome.refused[0]
    assert "thread/new" in outcome.refused[0]
    assert [key[-1] for key in states_pg.records] == ["t2"]


async def test_prune_ops(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    from datetime import timedelta

    subject = ("alerts", "agent", "a", "thread", "t1")
    states_pg.applied_ops[(*subject, "stale")] = states_pg.now() - timedelta(days=40)
    states_pg.applied_ops[(*subject, "fresh")] = states_pg.now()
    removed = await store.prune_ops(30)
    assert removed == 1
    assert list(states_pg.applied_ops) == [(*subject, "fresh")]


async def test_prune_expired_honors_per_state_and_default(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    from datetime import timedelta

    old = states_pg.now() - timedelta(days=100)
    young = states_pg.now() - timedelta(days=30)
    # a state with its own short retention → its old record expires
    states_pg.seed_declaration("shortlived", retention_days=10)
    states_pg.seed_record("shortlived", "agent", "a", "thread", "t1", {"n": 1}, updated_at=old)
    # a state relying on the global default (50 days): the 100-day record expires under it,
    # the 30-day one survives — the COALESCE(per-state, default) predicate on each row
    states_pg.seed_declaration("defaulted", retention_days=None)
    states_pg.seed_record("defaulted", "agent", "a", "thread", "old", {"n": 1}, updated_at=old)
    states_pg.seed_record("defaulted", "agent", "a", "thread", "young", {"n": 2}, updated_at=young)
    counts = await store.prune_expired(50)  # global default 50 days
    assert counts == {"shortlived": 1, "defaulted": 1}
    assert ("defaulted", "agent", "a", "thread", "young") in states_pg.records


async def test_prune_expired_none_default_keeps_all(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    from datetime import timedelta

    states_pg.seed_declaration("forever", retention_days=None)
    states_pg.seed_record(
        "forever", "agent", "a", "thread", "t1", {"n": 1}, updated_at=states_pg.now() - timedelta(days=999)
    )
    assert await store.prune_expired(None) == {}
    assert len(states_pg.records) == 1


async def test_the_longest_accepted_retention_stops_no_other_states_prune(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    from datetime import timedelta

    old = states_pg.now() - timedelta(days=100)
    states_pg.seed_declaration("longest", retention_days=MAX_RETENTION_DAYS)
    states_pg.seed_record("longest", "agent", "a", "thread", "t1", {"n": 1}, updated_at=old)
    states_pg.seed_declaration("shortlived", retention_days=10)
    states_pg.seed_record("shortlived", "agent", "a", "thread", "t1", {"n": 1}, updated_at=old)
    assert await store.prune_expired(None) == {"shortlived": 1}
    assert await store.prune_ops(MAX_RETENTION_DAYS) == 0
