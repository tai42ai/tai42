"""The alias-aware ``state_records`` read SQL — single-record and view reads (with
``folded_from``) and the backup exporter's record/alias reads — driven against the in-memory
fake Postgres (the ``states_pg``/``store`` fixtures in ``conftest``).
"""

from __future__ import annotations

from tai42_contract.conversations import ConversationTargetKind
from tai42_contract.states.models import CompletedOrigin, StateSubject

from tai42_skeleton.states.service.catalog import CatalogSnapshot
from tai42_skeleton.states.store.store import PostgresStatesStore

from .conftest import FakeStatesPg

_ORIGIN = CompletedOrigin(door="api:conversations-messages", turn_id="t1", inbound_id="i1")


async def _admit(subject_kinds: list[str], canonical: StateSubject) -> None:
    """A permissive in-transaction subject check."""


def _link(pg: FakeStatesPg, old: str, new: str) -> None:
    """Merge the thread ``old`` into ``new`` in ``alerts``."""
    pg.aliases[("alerts", "agent", "a", "thread", old)] = {
        "state": "alerts",
        "target_kind": "agent",
        "target_name": "a",
        "alias_kind": "thread",
        "alias_key": old,
        "canonical_kind": "thread",
        "canonical_key": new,
        "mode": "switch",
    }


def _subj(key="t1", kind="thread", tk: ConversationTargetKind = "agent", tn="a"):
    return StateSubject(target_kind=tk, target_name=tn, kind=kind, key=key)


async def test_read_record_view_hit_and_miss(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    assert (await store.read_record_view("alerts", _subj()))["data"] is None
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    view = await store.read_record_view("alerts", _subj())
    assert view["data"] == {"n": 1}
    assert view["seq"] is not None


async def test_read_record_view_resolves_alias(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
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
    data = (await store.read_record_view("alerts", _subj(key="old")))["data"]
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


async def test_read_record_view_names_the_survivor_and_its_merged_names_with_no_record(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    states_pg.seed_declaration("alerts")
    _link(states_pg, "old", "new")
    view = await store.read_record_view("alerts", _subj(key="old"))
    assert view is not None
    assert (view["data"], view["seq"]) == (None, None)
    assert (view["canonical_subject"].key, [s.key for s in view["folded_from"]]) == ("new", ["old"])


async def test_a_record_and_its_merge_link_are_read_in_one_statement(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.seed_record("alerts", "agent", "a", "thread", "new", {"n": 9})
    _link(states_pg, "old", "new")
    states_pg.executed.clear()
    await store.read_record_view("alerts", _subj(key="old"))
    assert len(states_pg.executed) == 1


async def test_the_history_of_a_merged_subject_shows_the_writes_under_each_of_its_names(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    states_pg.seed_declaration("alerts")

    async def write(key: str, n: int) -> None:
        await store.replace(
            "alerts", _subj(key=key), {"n": n}, origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=_admit
        )

    await write("old", 1)
    await write("new", 2)
    await write("other", 3)
    await store.fold_subject(
        "alerts",
        _subj(key="old"),
        _subj(key="new"),
        "switch",
        origin=_ORIGIN,
        catalog=catalog,
        validate_subjects_in_txn=_admit,
    )
    await write("old", 4)
    written = [w["id"] for w in states_pg.writes if w["subject_key"] != "other"]
    for name in ("old", "new"):
        page = await store.writes("alerts", _subj(key=name), limit=3, before=None)
        rest = await store.writes("alerts", _subj(key=name), limit=3, before=page[-1]["id"])
        assert [w["id"] for w in page + rest] == sorted(written, reverse=True)
    assert {w["inbound_id"] for w in page} == {"i1"}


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
