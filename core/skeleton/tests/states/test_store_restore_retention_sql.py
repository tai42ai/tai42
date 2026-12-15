"""The backup restore SQL (records validated-and-audited, aliases upserted) and the retention
sweep SQL (op-ledger prune, per-state/default expired-record prune) — driven against the
in-memory fake Postgres (the ``states_pg``/``store`` fixtures in ``conftest``).
"""

from __future__ import annotations

import pytest
from tai42_contract.conversations import ConversationTargetKind
from tai42_contract.states.errors import StateNotFoundError
from tai42_contract.states.models import CompletedOrigin, StateSubject

from tai42_skeleton.states.service.catalog import CatalogSnapshot
from tai42_skeleton.states.store import PostgresStatesStore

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
    await store.restore_records("alerts", rows, origin=_ORIGIN, catalog=catalog, admit_persons_in_txn=_admit_persons)
    assert (await store.read_record("alerts", _subj(key="t1")))[0] == {"n": 1}
    assert len([w for w in states_pg.writes if w["paths"] == [[]]]) == 2


async def test_restore_records_undeclared_raises(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    with pytest.raises(StateNotFoundError):
        await store.restore_records("nope", [], origin=_ORIGIN, catalog=catalog, admit_persons_in_txn=_admit_persons)


async def test_restore_aliases_upserts(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    rows = [
        {
            "target_kind": "agent",
            "target_name": "a",
            "alias_kind": "thread",
            "alias_key": "old",
            "canonical_kind": "thread",
            "canonical_key": "new",
            "mode": "switch",
        }
    ]
    await store.restore_aliases("alerts", rows, admit_persons_in_txn=_admit_persons)
    assert states_pg.aliases[("alerts", "agent", "a", "thread", "old")]["canonical_key"] == "new"
    # a second restore of the same alias key overwrites (ON CONFLICT DO UPDATE), never errors
    rows[0]["canonical_key"] = "newer"
    await store.restore_aliases("alerts", rows, admit_persons_in_txn=_admit_persons)
    assert states_pg.aliases[("alerts", "agent", "a", "thread", "old")]["canonical_key"] == "newer"


async def test_prune_ops(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    from datetime import timedelta

    states_pg.applied_ops["stale"] = states_pg.now() - timedelta(days=40)
    states_pg.applied_ops["fresh"] = states_pg.now()
    removed = await store.prune_ops(30)
    assert removed == 1
    assert "stale" not in states_pg.applied_ops
    assert "fresh" in states_pg.applied_ops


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
