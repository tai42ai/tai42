"""The alias-aware ``state_records`` read SQL — single-record and view reads (with
``folded_from``) and the backup exporter's record/alias reads — driven against the in-memory
fake Postgres (the ``states_pg``/``store`` fixtures in ``conftest``).
"""

from __future__ import annotations

from tai42_contract.conversations import ConversationTargetKind
from tai42_contract.states.models import StateSubject

from tai42_skeleton.states.store import PostgresStatesStore

from .conftest import FakeStatesPg


def _subj(key="t1", kind="thread", tk: ConversationTargetKind = "agent", tn="a"):
    return StateSubject(target_kind=tk, target_name=tn, kind=kind, key=key)


async def test_read_record_hit_and_miss(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    assert await store.read_record("alerts", _subj()) == (None, None)
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    data, seq = await store.read_record("alerts", _subj())
    assert data == {"n": 1}
    assert seq is not None


async def test_read_record_resolves_alias(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.seed_record("alerts", "agent", "a", "thread", "new", {"n": 9})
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
    data, _seq = await store.read_record("alerts", _subj(key="old"))
    assert data == {"n": 9}


async def test_read_record_view_reports_folded_from(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.seed_record("alerts", "agent", "a", "thread", "new", {"n": 9})
    for old in ("b-old", "a-old"):
        states_pg.aliases[("alerts", "agent", "a", "thread", old)] = {
            "state": "alerts",
            "target_kind": "agent",
            "target_name": "a",
            "alias_kind": "thread",
            "alias_key": old,
            "canonical_kind": "thread",
            "canonical_key": "new",
            "mode": "switch",
        }
    view = await store.read_record_view("alerts", _subj(key="a-old"))
    assert view is not None
    assert view["canonical_subject"].key == "new"
    assert [s.key for s in view["folded_from"]] == ["a-old", "b-old"]
    assert await store.read_record_view("alerts", _subj(key="ghost")) is None


async def test_export_records_and_list_aliases(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.seed_record("alerts", "agent", "b", "thread", "t1", {"n": 2})
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    exported = await store.export_records("alerts")
    assert exported == [
        {"target_kind": "agent", "target_name": "a", "subject_kind": "thread", "subject_key": "t1", "data": {"n": 1}},
        {"target_kind": "agent", "target_name": "b", "subject_kind": "thread", "subject_key": "t1", "data": {"n": 2}},
    ]
    states_pg.aliases[("alerts", "agent", "a", "thread", "old")] = {
        "state": "alerts",
        "target_kind": "agent",
        "target_name": "a",
        "alias_kind": "thread",
        "alias_key": "old",
        "canonical_kind": "thread",
        "canonical_key": "t1",
        "mode": "merge",
    }
    aliases = await store.list_aliases("alerts")
    assert aliases[0]["alias_key"] == "old"
    assert aliases[0]["mode"] == "merge"


async def test_the_records_stream_reads_the_states_records_in_order_on_the_callers_transaction(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.seed_declaration("beacons")
    states_pg.seed_record("alerts", "agent", "b", "thread", "t1", {"n": 2})
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    states_pg.seed_record("beacons", "agent", "a", "thread", "t1", {"n": 3})
    transactions = states_pg.transactions
    async with store.begin() as conn:
        streamed = [(row["target_name"], row["data"]) async for row in store.stream_state_records(conn, "alerts")]
    assert streamed == [("a", {"n": 1}), ("b", {"n": 2})]
    assert states_pg.transactions == transactions + 1
