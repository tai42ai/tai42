"""The ``state_templates`` and ``state_attachments`` SQL — template reads/upsert/delete, attach
reads, and the effective-schema-recomposing attach writes — driven against the in-memory fake
Postgres (the ``states_pg``/``store`` fixtures in ``conftest``).
"""

from __future__ import annotations

import pytest
from tai42_contract.states.errors import StateNotFoundError

from tai42_skeleton.states.store import PostgresStatesStore

from .conftest import FakeStatesPg


async def test_template_upsert_get_list_delete(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    assert await store.get_template("m") is None
    await store.upsert_template("m", {"name": "m"}, "hash-1")
    row = await store.get_template("m")
    assert row is not None
    assert row["shipped_hash"] == "hash-1"
    await store.upsert_template("m", {"name": "m", "v": 2}, None)  # operator upload clears the hash
    updated = await store.get_template("m")
    assert updated is not None
    assert updated["shipped_hash"] is None
    await store.upsert_template("a", {"name": "a"}, None)
    assert [r["name"] for r in await store.list_templates()] == ["a", "m"]
    assert await store.delete_template("m") is True
    assert await store.delete_template("m") is False


async def test_attached_template_counts(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    for state, template in (("s1", "m1"), ("s2", "m1"), ("s1", "m2")):
        states_pg.attachments[(state, template)] = {
            "state": state,
            "template": template,
            "path": [],
            "parameters": {},
            "declarations": {},
            "updated_at": states_pg.tick(),
        }
    assert await store.attached_template_counts() == {"m1": 2, "m2": 1}


async def test_attach_reads(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    for state, template in (("s1", "m2"), ("s1", "m1"), ("s2", "m1")):
        states_pg.attachments[(state, template)] = {
            "state": state,
            "template": template,
            "path": ["p"],
            "parameters": {"k": 1},
            "declarations": {},
            "updated_at": states_pg.tick(),
        }
    assert await store.get_attachment("s1", "m1") is not None
    assert await store.get_attachment("s1", "nope") is None
    assert [r["template"] for r in await store.list_attachments_for_state("s1")] == ["m1", "m2"]
    assert [r["state"] for r in await store.list_attachments_of_template("m1")] == ["s1", "s2"]
    assert [(r["state"], r["template"]) for r in await store.list_all_attachments()] == [
        ("s1", "m1"),
        ("s1", "m2"),
        ("s2", "m1"),
    ]


async def test_upsert_attach_writes_row_and_effective_schema(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    states_pg.seed_declaration("alerts")
    eff = {"type": "object", "properties": {"a": {"type": "object"}}}
    await store.upsert_attachment("alerts", "m", ["a"], {"k": 1}, {"d": 2}, effective_schema=eff)
    assert states_pg.attachments[("alerts", "m")]["path"] == ["a"]
    assert states_pg.declarations["alerts"]["effective_schema"] == eff
    # a second upsert on the same (state, template) updates in place
    await store.upsert_attachment("alerts", "m", ["b"], {}, {}, effective_schema=eff)
    assert states_pg.attachments[("alerts", "m")]["path"] == ["b"]


async def test_upsert_attach_undeclared_raises(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    with pytest.raises(StateNotFoundError):
        await store.upsert_attachment("nope", "m", ["a"], {}, {}, effective_schema={})


async def test_update_attach_declarations(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.attachments[("alerts", "m")] = {
        "state": "alerts",
        "template": "m",
        "path": ["a"],
        "parameters": {},
        "declarations": {"old": 1},
        "updated_at": states_pg.tick(),
    }
    eff = {"type": "object", "properties": {"a": {"type": "object"}}}
    assert await store.update_attachment_declarations("alerts", "m", {"new": 2}, effective_schema=eff) is True
    assert states_pg.attachments[("alerts", "m")]["declarations"] == {"new": 2}
    assert states_pg.declarations["alerts"]["effective_schema"] == eff
    # no such attach → False (and the declaration lock passed since the state exists)
    assert await store.update_attachment_declarations("alerts", "absent", {}, effective_schema=eff) is False


async def test_update_attach_declarations_undeclared_raises(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    with pytest.raises(StateNotFoundError):
        await store.update_attachment_declarations("nope", "m", {}, effective_schema={})


async def test_update_attach_parameters(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.attachments[("alerts", "m")] = {
        "state": "alerts",
        "template": "m",
        "path": ["a"],
        "parameters": {"k": 1},
        "declarations": {},
        "updated_at": states_pg.tick(),
    }
    eff = {"type": "object", "properties": {"a": {"type": "object"}}}
    assert await store.update_attachment_parameters("alerts", "m", {"k": 2}, effective_schema=eff) is True
    assert states_pg.attachments[("alerts", "m")]["parameters"] == {"k": 2}
    assert await store.update_attachment_parameters("alerts", "absent", {}, effective_schema=eff) is False


async def test_update_attach_parameters_undeclared_raises(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    with pytest.raises(StateNotFoundError):
        await store.update_attachment_parameters("nope", "m", {}, effective_schema={})


async def test_delete_attach(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    states_pg.seed_declaration("alerts")
    states_pg.attachments[("alerts", "m")] = {
        "state": "alerts",
        "template": "m",
        "path": ["a"],
        "parameters": {},
        "declarations": {},
        "updated_at": states_pg.tick(),
    }
    eff = {"type": "object", "properties": {}}
    assert await store.delete_attachment("alerts", "m", effective_schema=eff) is True
    assert ("alerts", "m") not in states_pg.attachments
    assert states_pg.declarations["alerts"]["effective_schema"] == eff
    assert await store.delete_attachment("alerts", "m", effective_schema=eff) is False


async def test_delete_attach_undeclared_raises(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    with pytest.raises(StateNotFoundError):
        await store.delete_attachment("nope", "m", effective_schema={})


async def test_a_fetched_row_is_a_snapshot_a_later_write_leaves_unchanged(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    """A read returns the row as it stood when the statement ran, as a database read does."""
    await store.upsert_template("m", {"name": "m", "v": 1}, None)
    states_pg.seed_declaration("alerts")
    template = await store.get_template("m")
    declaration = await store.get_declaration("alerts")
    listed = await store.list_templates()
    assert template is not None
    assert declaration is not None
    template_version, declaration_version = template["version"], declaration["version"]
    await store.upsert_template("m", {"name": "m", "v": 2}, None)
    await store.upsert_attachment("alerts", "m", ["a"], {}, {}, effective_schema={"type": "object"})
    assert template["body"] == {"name": "m", "v": 1}
    assert template["version"] == template_version
    assert listed[0]["body"] == {"name": "m", "v": 1}
    assert declaration["version"] == declaration_version
    assert declaration["effective_schema"] != {"type": "object"}
