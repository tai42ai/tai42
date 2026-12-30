"""The ``state_declarations`` SQL — reads, guarded schema change, cascade delete, and record
counts/field stats — driven against the in-memory fake Postgres (the ``states_pg``/``store``
fixtures in ``conftest``), so each method's statement shape runs through its true SQL with no
live database.
"""

from __future__ import annotations

import pytest
from tai42_contract.states.models import CompletedOrigin

from tai42_skeleton.states.store import PostgresStatesStore
from tai42_skeleton.states.store.held_saves import HeldUnderLock
from tai42_skeleton.states.store.migrations import RecordMigration

from .conftest import FakeStatesPg
from .guarded_writes import redeclare
from .owned_rows import STATE_OWNERSHIP


async def test_get_declaration_hit_and_miss(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    assert await store.get_declaration("alerts") is None
    states_pg.seed_declaration("alerts", description="the alerts state")
    row = await store.get_declaration("alerts")
    assert row is not None
    assert row["name"] == "alerts"
    assert row["description"] == "the alerts state"


async def test_list_declarations_ordered_by_name(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("zeta")
    states_pg.seed_declaration("alpha")
    states_pg.seed_declaration("mid")
    assert [r["name"] for r in await store.list_declarations()] == ["alpha", "mid", "zeta"]


async def test_upsert_declaration_inserts_then_updates(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    await store.upsert_declaration("alerts", "d1", schema, ["thread"], "thread", None, ownership=STATE_OWNERSHIP)
    # effective_schema defaults to the base schema when omitted
    row = states_pg.declarations["alerts"]
    assert row["effective_schema"] == schema
    assert row["subject_kinds"] == ["thread"]
    await store.upsert_declaration(
        "alerts", "d2", schema, ["thread", "person"], "thread", 30, ownership=STATE_OWNERSHIP
    )
    row = states_pg.declarations["alerts"]
    assert row["description"] == "d2"
    assert row["subject_kinds"] == ["thread", "person"]
    assert row["retention_days"] == 30
    assert len(states_pg.declarations) == 1  # updated in place, not duplicated


async def test_upsert_declaration_uses_explicit_effective_schema(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    base = {"type": "object", "properties": {"n": {"type": "integer"}}}
    effective = {"type": "object", "properties": {"n": {"type": "integer"}, "x": {"type": "string"}}}
    await store.upsert_declaration(
        "alerts", "", base, ["thread"], "thread", None, effective_schema=effective, ownership=STATE_OWNERSHIP
    )
    assert states_pg.declarations["alerts"]["effective_schema"] == effective


async def test_a_guarded_change_of_a_new_state_calls_decide_with_no_existing(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    seen: list[tuple] = []

    async def decide(existing, per_kind, held, records):
        seen.append((existing, per_kind, held))

    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    await redeclare(store, "alerts", schema, decide=decide)
    assert seen == [(None, {}, HeldUnderLock(saves=[], records=[], uncounted=[]))]
    assert "alerts" in states_pg.declarations


async def test_a_guarded_change_reads_per_kind_counts_under_lock(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    states_pg.seed_declaration("alerts", schema=schema, subject_kinds=["thread", "person"])
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    states_pg.seed_record("alerts", "agent", "a", "thread", "t2", {"n": 2})
    states_pg.seed_record("alerts", "agent", "a", "person", "p1", {"n": 3})
    seen: dict = {}

    async def decide(existing, per_kind, held, records):
        seen.update(per_kind)

    await redeclare(store, "alerts", schema, subject_kinds=("thread", "person"), decide=decide)
    assert seen == {"thread": 2, "person": 1}


async def test_a_guarded_change_decide_raise_rolls_back(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    states_pg.seed_declaration("alerts", schema=schema, description="original")

    async def decide(existing, per_kind, held, records):
        raise ValueError("refused")

    with pytest.raises(ValueError, match="refused"):
        await redeclare(store, "alerts", schema, description="changed", decide=decide)
    # the txn rolled back — the description is untouched
    assert states_pg.declarations["alerts"]["description"] == "original"


async def test_a_guarded_change_streams_only_the_states_records(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    states_pg.seed_declaration("alerts", schema=schema)
    states_pg.seed_declaration("beacons", schema=schema)
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    states_pg.seed_record("alerts", "agent", "a", "thread", "t2", {"n": 2})
    states_pg.seed_record("beacons", "agent", "a", "thread", "t1", {"n": 3})
    seen: list[tuple] = []

    async def decide(existing, per_kind, held, records):
        seen.extend([(row["subject_key"], row["data"]) async for row in records])

    await redeclare(store, "alerts", schema, decide=decide)
    assert seen == [("t1", {"n": 1}), ("t2", {"n": 2})]


async def test_a_guarded_change_migrates_the_records_and_keeps_the_history(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    states_pg.seed_declaration("alerts", schema=schema)
    states_pg.seed_declaration("beacons", schema=schema)
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    states_pg.seed_record("alerts", "agent", "a", "thread", "t2", {"n": 2})
    states_pg.seed_record("beacons", "agent", "a", "thread", "t1", {"n": 3})

    async def migrate(row):
        return {"n": row["data"]["n"] * 10}

    saved = await redeclare(
        store,
        "alerts",
        schema,
        migration=RecordMigration(program=".n *= 10", migrate=migrate, origin=CompletedOrigin(door="api", actor="u")),
    )
    assert saved.migrated == 2
    assert {key[0] + "/" + key[4]: row["data"]["n"] for key, row in states_pg.records.items()} == {
        "alerts/t1": 10,
        "alerts/t2": 20,
        "beacons/t1": 3,
    }
    assert [(w["subject_key"], w["door"], w["actor"]) for w in states_pg.writes] == [
        ("t1", "api", "u"),
        ("t2", "api", "u"),
    ]
    (entry,) = await store.list_migrations("alerts")
    assert (entry["to_version"], entry["records"], entry["program"]) == (saved.version, 2, ".n *= 10")
    assert await store.list_migrations("beacons") == []

    assert await store.delete_declaration("alerts") is True
    assert await store.list_migrations("alerts") == []


async def test_a_migration_that_raises_rolls_back_every_table(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    states_pg.seed_declaration("alerts", schema=schema, description="original")
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    states_pg.seed_record("alerts", "agent", "a", "thread", "t2", {"n": 2})

    async def migrate(row):
        if row["subject_key"] == "t2":
            raise ValueError("refused")
        return {"n": 10}

    with pytest.raises(ValueError, match="refused"):
        await redeclare(
            store,
            "alerts",
            schema,
            description="changed",
            migration=RecordMigration(program=".", migrate=migrate, origin=CompletedOrigin(door="api", actor="u")),
        )
    assert states_pg.declarations["alerts"]["description"] == "original"
    assert [row["data"] for row in states_pg.records.values()] == [{"n": 1}, {"n": 2}]
    assert states_pg.writes == []
    assert states_pg.migrations == []


async def test_delete_declaration_cascades_and_reports(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    states_pg.attachments[("alerts", "m")] = {
        "state": "alerts",
        "template": "m",
        "path": ["a"],
        "parameters": {},
        "declarations": {},
        "updated_at": states_pg.tick(),
    }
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
    states_pg.writes.append(
        {
            "id": 1,
            "state": "alerts",
            "target_kind": "agent",
            "target_name": "a",
            "subject_kind": "thread",
            "subject_key": "t1",
            "seq": 1.0,
            "at": states_pg.tick(),
            "door": "api:states",
            "actor": None,
            "consumer": "c",
            "meta": None,
            "run_id": None,
            "turn_id": None,
            "paths": [[]],
            "op_id": None,
        }
    )
    of_a_run = ("", "", "", "", "", "run-1")
    states_pg.applied_ops = {
        key: states_pg.now() for key in [("alerts", "agent", "a", "thread", "t1", "op-1"), of_a_run]
    }
    assert await store.delete_declaration("alerts") is True
    assert states_pg.declarations == {}
    assert states_pg.records == {}
    assert states_pg.attachments == {}
    assert states_pg.aliases == {}
    assert states_pg.writes == []
    assert list(states_pg.applied_ops) == [of_a_run]


async def test_delete_declaration_absent_returns_false(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    assert await store.delete_declaration("nope") is False


async def test_count_records(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    assert await store.count_records("alerts") == 0
    states_pg.seed_declaration("alerts")
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    states_pg.seed_record("alerts", "agent", "a", "thread", "t2", {"n": 2})
    assert await store.count_records("alerts") == 2


async def test_count_records_for_targets(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.seed_declaration("status")
    states_pg.seed_record("alerts", "tool", "weather", "thread", "t1", {"n": 1})
    states_pg.seed_record("status", "tool", "weather", "thread", "t1", {"n": 2})
    states_pg.seed_record("alerts", "tool", "echo", "thread", "t1", {"n": 3})
    states_pg.seed_record("alerts", "agent", "weather", "thread", "t1", {"n": 4})
    assert await store.count_records_for_targets("tool", ["weather", "echo", "unused"]) == {"weather": 2, "echo": 1}


async def test_field_stats(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1, "x": "y"})
    states_pg.seed_record("alerts", "agent", "a", "thread", "t2", {"n": 2})
    states_pg.seed_record("alerts", "agent", "a", "person", "p1", {"x": "z"})
    records, per_field, per_kind = await store.field_stats("alerts")
    assert records == 3
    assert per_field == {"n": 2, "x": 2}
    assert per_kind == {"thread": 2, "person": 1}
    assert list(per_kind) == ["person", "thread"]
