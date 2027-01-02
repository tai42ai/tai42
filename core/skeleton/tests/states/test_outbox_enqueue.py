"""The commit as one pending save: what the ``state_outbox`` row carries, and what enqueues nothing.

Driven on the faithful in-memory Postgres with the save's dispatch held back, so the enqueued
row is observed before anything applies it. The deferred-call kind ``probe`` is a neutral
synthetic consumer registered under the ``tool`` kind name the unit's ``defer_call`` uses.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.states import StateAttach, StateBinding, StateUpdate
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
from tai42_contract.template import TemplatedText

from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.outbox import enqueue as enqueue_mod
from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.states.service.unit import current_state_unit
from tai42_skeleton.tools.state_binding import apply_binding_updates

from .._fakes.settled_attaches import settled
from .conftest import FakeStatesPg, ProbeKind
from .fake_service_store import binding_app

pytestmark = pytest.mark.usefixtures("door_context")

_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}, "note": {"type": "string"}}}


def _subject(key: str = "t1") -> StateSubject:
    return StateSubject(target_kind="agent", target_name="a", kind="thread", key=key)


def _write(subject: StateSubject, ops: list[dict[str, Any]], *, run_id: str | None = None) -> StateBatchWrite:
    return StateBatchWrite(state="notes", subject=subject, ops=ops, origin=WriteOrigin(consumer="c", run_id=run_id))


@pytest.fixture
def held_back(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, bool, bool]]:
    """Hold every enqueued save back from its apply; record what would have been dispatched."""
    dispatched: list[tuple[int, bool, bool]] = []

    async def _hold(service: Any, row_id: int, *, has_records: bool, has_calls: bool) -> None:
        dispatched.append((row_id, has_records, has_calls))

    monkeypatch.setattr(enqueue_mod, "dispatch_pending_save", _hold)
    return dispatched


def _decl() -> StateDeclaration:
    return StateDeclaration(name="notes", schema=_SCHEMA, subject_kinds=["thread"], default_subject_kind="thread")


async def test_the_row_carries_every_item_subject_key_and_origin(
    pg_svc: StatesService, states_pg: FakeStatesPg, held_back: list
) -> None:
    await pg_svc.put_declaration(_decl())
    states_pg.aliases[("notes", "agent", "a", "thread", "old")] = {
        "state": "notes",
        "target_kind": "agent",
        "target_name": "a",
        "alias_kind": "thread",
        "alias_key": "old",
        "canonical_kind": "thread",
        "canonical_key": "t1",
        "mode": "switch",
    }
    states_pg.seed_record("notes", "agent", "a", "thread", "t1", {"n": 1})
    ctx = StateContext(
        door="api:conversations-messages",
        candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "p-1"}),
        thread="t1",
        actor="alice",
        turn_id="turn-1",
        run="run-1",
    )
    with state_context(ctx):
        async with pg_svc.open_unit() as unit:
            # The consumer's own run id stays on the write's origin; the save names the index's run.
            await unit.stage([_write(_subject(), [{"op": "set", "path": ["n"], "value": 2}], run_id="consumer-run")])
            await unit.stage_replace("notes", _subject("t2"), {"note": "x"}, WriteOrigin(consumer="c"))
            result = await unit.commit()
    assert result.outbox_id == "1"
    assert held_back == [(1, True, False)]
    row = states_pg.outbox[1]
    assert row["status"] == "pending"
    assert row["run_id"] == "run-1"
    assert row["states"] == ["notes"]
    assert set(row["record_keys"]) == {
        '["notes","agent","a","thread","t1"]',
        '["notes","agent","a","thread","old"]',
        '["notes","agent","a","thread","t2"]',
    }
    assert set(row["subject_keys"]) == {
        '["agent","a","thread","t1"]',
        '["agent","a","thread","old"]',
        '["agent","a","thread","t2"]',
        '["agent","a","person","p-1"]',
    }
    assert row["targets"] == ['["agent","a"]']
    first, second = row["records"]
    assert first["kind"] == "batch"
    assert first["write"]["ops"] == [{"op": "set", "path": ["n"], "value": 2}]
    assert first["completed_origin"]["door"] == "api:conversations-messages"
    assert first["completed_origin"]["actor"] == "alice"
    assert first["completed_origin"]["turn_id"] == "turn-1"
    assert first["paths"] == [["n"]]
    assert first["provisional"]["data"] == {"n": 2}
    assert second["kind"] == "replace"
    assert second["data"] == {"note": "x"}
    subjects = {s["subject"]["key"]: s for s in row["subjects"]}
    assert subjects["t1"]["aliases"] == [{"target_kind": "agent", "target_name": "a", "kind": "thread", "key": "old"}]
    assert subjects["t1"]["projected"] == {"n": 2}
    assert subjects["t1"]["base_seq"] is not None
    assert subjects["t2"]["base_seq"] is None
    assert subjects["t2"]["projected"] == {"note": "x"}
    assert row["calls"] == []
    assert not states_pg.writes  # nothing applied yet


async def test_the_row_carries_the_trace_and_the_span_live_when_the_save_was_staged(
    pg_svc: StatesService, states_pg: FakeStatesPg, held_back: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = SimpleNamespace(current_trace_id=lambda: "a" * 32, current_span_id=lambda: "b" * 16)
    monkeypatch.setattr("tai42_skeleton.monitoring.registry.get_monitoring", lambda: SimpleNamespace(writer=writer))
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject(), [{"op": "set", "path": ["n"], "value": 2}])])
        await unit.commit()
    assert (states_pg.outbox[1]["trace_id"], states_pg.outbox[1]["parent_span_id"]) == ("a" * 32, "b" * 16)


async def test_a_save_staged_with_no_live_span_carries_no_trace(
    pg_svc: StatesService, states_pg: FakeStatesPg, held_back: list
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.stage([_write(_subject(), [{"op": "set", "path": ["n"], "value": 2}])])
        await unit.commit()
    assert (states_pg.outbox[1]["trace_id"], states_pg.outbox[1]["parent_span_id"]) == (None, None)


async def test_an_empty_unit_enqueues_nothing(pg_svc: StatesService, states_pg: FakeStatesPg, held_back: list) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        result = await unit.commit()
    assert result.outbox_id is None
    assert result.results == []
    assert not states_pg.outbox
    assert held_back == []


async def test_a_calls_only_row_starts_in_calls_and_names_the_run_it_was_committed_in(
    pg_svc: StatesService, states_pg: FakeStatesPg, held_back: list, probe: ProbeKind
) -> None:
    await pg_svc.put_declaration(_decl())
    with state_context(StateContext(door="api:tools", candidates=None, thread=None, run="run-7")):
        async with pg_svc.open_unit() as unit:
            await unit.defer_call("echo", {"x": 1})
            result = await unit.commit()
    assert result.deferred_calls == 1
    row = states_pg.outbox[int(result.outbox_id or 0)]
    assert row["status"] == "calls"
    assert row["records_applied_at"] is not None
    assert row["run_id"] == "run-7"
    assert row["calls"] == [{"kind": "tool", "target": "echo", "payload": {"target": "echo", "arguments": {"x": 1}}}]


async def test_a_save_committed_in_no_dispatchs_scope_names_no_run(
    pg_svc: StatesService, states_pg: FakeStatesPg, held_back: list, probe: ProbeKind
) -> None:
    await pg_svc.put_declaration(_decl())
    with state_context(StateContext(door="api:tools", candidates=None, thread=None)):
        async with pg_svc.open_unit() as unit:
            await unit.defer_call("echo", {"x": 1})
            result = await unit.commit()
    assert states_pg.outbox[int(result.outbox_id or 0)]["run_id"] is None
    assert held_back == [(1, False, True)]


async def test_a_discard_drops_the_calls(
    pg_svc: StatesService, states_pg: FakeStatesPg, held_back: list, probe: ProbeKind
) -> None:
    await pg_svc.put_declaration(_decl())
    async with pg_svc.open_unit() as unit:
        await unit.defer_call("echo", {})
        await unit.discard()
    assert not states_pg.outbox


_SUBJECT_JQ = '{target_kind: "agent", target_name: "a", kind: "thread", key: "t1"}'


async def test_door_binding_updates_with_no_unit_open_enqueue_one_pending_save(
    pg_svc: StatesService, states_pg: FakeStatesPg, held_back: list
) -> None:
    await pg_svc.put_declaration(_decl())
    binding = StateBinding(
        states=[
            StateAttach(
                state="notes",
                subject_expr=TemplatedText(content=_SUBJECT_JQ),
                updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["n"], value: 7}]'))],
            )
        ]
    )
    await apply_binding_updates(binding_app(pg_svc), settled(binding), {}, {}, door_id="d1")
    assert not states_pg.records  # enqueued, not applied
    assert [r["write"]["ops"] for r in states_pg.outbox[1]["records"]] == [[{"op": "set", "path": ["n"], "value": 7}]]
    assert current_state_unit() is None


_COUNTER_TEMPLATE = StateTemplateDocument.model_validate(
    {
        "name": "counter",
        "schema": {"type": "object", "properties": {"count": {"type": "integer"}}},
        "template_jq": {
            "bump": {
                "purpose": "update",
                "writes": [["count"]],
                "jq": {"content": '[{op: "set", path: ["count"], value: ((.count // 0) + 1)}]'},
            },
        },
    }
)


async def test_a_two_item_batch_on_one_subject_enqueues_item_twos_ops_over_item_ones_projection(
    pg_svc: StatesService, states_pg: FakeStatesPg, held_back: list
) -> None:
    await pg_svc.put_declaration(
        StateDeclaration(name="notes", schema=_SCHEMA, subject_kinds=["thread"], default_subject_kind="thread")
    )
    await pg_svc.put_template(_COUNTER_TEMPLATE, replace=False)
    await pg_svc.attach("notes", "counter", AttachBody(path=[]))
    bump = StateBatchWrite(state="notes", subject=_subject(), template_jq="bump", origin=WriteOrigin(consumer="c"))
    result = await pg_svc.enqueue_batch([bump, bump])
    assert [r.data for r in result.results] == [{"count": 1}, {"count": 2}]
    row = states_pg.outbox[int(result.outbox_id or 0)]
    # Item 2's update program read item 1's projection, not the committed (absent) record.
    assert row["records"][1]["applied_ops"] == [{"op": "set", "path": ["count"], "value": 2}]
    assert row["subjects"][0]["projected"] == {"count": 2}
    assert current_state_unit() is None


async def test_enqueue_batch_of_nothing_enqueues_nothing(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    result = await pg_svc.enqueue_batch([])
    assert result.outbox_id is None
    assert not states_pg.outbox


def test_record_keys_are_injective_for_any_key_text() -> None:
    from tai42_skeleton.states.outbox.keys import record_key, subject_key

    a = record_key("s", StateSubject(target_kind="agent", target_name="a|b", kind="thread", key="c"))
    b = record_key("s", StateSubject(target_kind="agent", target_name="a", kind="thread", key="b|c"))
    assert a != b
    assert json.loads(subject_key("agent", "a", "thread", 'k"[]')) == ["agent", "a", "thread", 'k"[]']


async def test_a_removed_state_takes_its_part_of_a_save_and_leaves_the_rest_in_order(
    pg_svc: StatesService, states_pg: FakeStatesPg, held_back: list, probe: ProbeKind
) -> None:
    for name in ("notes", "other"):
        await pg_svc.put_declaration(_decl().model_copy(update={"name": name}))
    async with pg_svc.open_unit() as unit:
        for value, state in enumerate(("notes", "other", "notes")):
            write = _write(_subject(), [{"op": "set", "path": ["n"], "value": value}])
            await unit.stage([write.model_copy(update={"state": state})])
        shared = int((await unit.commit()).outbox_id or 0)
    async with pg_svc.open_unit() as unit:
        await unit.defer_call("echo", {})
        stateless = int((await unit.commit()).outbox_id or 0)
    states_pg.outbox[stateless]["status"] = "failed"

    await pg_svc._store.remove_declarations(["other"])

    row = states_pg.outbox[shared]
    assert row["states"] == ["notes"]
    assert [item["write"]["ops"][0]["value"] for item in row["records"]] == [0, 2]
    assert [staged["state"] for staged in row["subjects"]] == ["notes"]
    assert row["record_keys"] == ['["notes","agent","a","thread","t1"]']
    assert row["subject_keys"] == ['["agent","a","thread","t1"]']

    await pg_svc._store.remove_declarations(["notes"])

    assert list(states_pg.outbox) == [stateless]
