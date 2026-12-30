"""A REAL Postgres exercise of the subject-keyed store: subject-column read/apply, the
``_trace`` stamp under a traced attach, the ``state_writes`` ledger row with the completed
origin + touched paths, subject fold/alias resolution, and content search.

This needs real Postgres semantics (jsonb ``@>``, ``clock_timestamp()``, row locks) — there
is no fake here. It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point
``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres. Selected without them, the test fails."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.states.models import CompletedOrigin, StateSubject
from tai42_kit.settings import reset_all_settings
from tai42_kit.states.templates import compose_effective_schema, validate_template
from tests._store_sql import execute_store_sql

from tai42_skeleton.states.db import STATES_COMPONENT
from tai42_skeleton.states.service.catalog import CatalogSnapshot
from tai42_skeleton.states.store import PostgresStatesStore, make_cursor
from tai42_skeleton.states.store.writes import DerivedOps

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains
from .guarded_writes import guarded
from .owned_rows import STATE_OWNERSHIP, TEMPLATE_OWNERSHIP

pytestmark = pytest.mark.integration

_ORIGIN = CompletedOrigin(
    consumer="consumer-x",
    meta={"source": "source1"},
    run_id="run1",
    door="api:conversations-messages",
    actor="user-1",
    turn_id="turn-1",
    inbound_id="inb-1",
)


async def _admit(subject_kinds, canonical):
    """A permissive in-txn subject check — these store tests isolate the store, not admission."""
    return None


@pytest.fixture
async def real_store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[PostgresStatesStore, str]]:
    require_real_pg("jsonb + row locking")
    reset_all_settings()
    await apply_platform_chains()
    state = f"st_{uuid.uuid4().hex[:12]}"
    yield PostgresStatesStore(), state
    # Every row this run wrote is scoped by the unique ``state``: the applied ops, a parked
    # run's among them, by the op ids' suffix, the template by its name (``state + "_m"``),
    # the rest by ``state``, so a re-run starts clean.
    await execute_store_sql("DELETE FROM state_writes WHERE state = %s", (state,), component=STATES_COMPONENT)
    await execute_store_sql("DELETE FROM state_subject_aliases WHERE state = %s", (state,), component=STATES_COMPONENT)
    await execute_store_sql("DELETE FROM state_records WHERE state = %s", (state,), component=STATES_COMPONENT)
    await execute_store_sql("DELETE FROM state_attachments WHERE state = %s", (state,), component=STATES_COMPONENT)
    await execute_store_sql(
        "DELETE FROM state_applied_ops WHERE op_id LIKE %s", (f"%:{state}",), component=STATES_COMPONENT
    )
    await execute_store_sql("DELETE FROM state_templates WHERE name = %s", (state + "_m",), component=STATES_COMPONENT)
    await execute_store_sql(
        "DELETE FROM state_outbox WHERE states @> ARRAY[%s]::text[]", (state,), component=STATES_COMPONENT
    )
    await execute_store_sql("DELETE FROM state_declarations WHERE name = %s", (state,), component=STATES_COMPONENT)


async def test_apply_read_writes_and_trace(real_store: tuple[PostgresStatesStore, str]) -> None:
    store, state = real_store
    schema = {
        "type": "object",
        "properties": {
            "a": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"id": {"type": "integer"}, "_trace": {"type": "object"}},
                        },
                    }
                },
            }
        },
    }
    await store.upsert_declaration(
        state, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    await store.upsert_template(
        state + "_m",
        {"kind": "state-template", "name": state + "_m", "schema": {"type": "object"}, "trace": {"enabled": True}},
        None,
        programs={},
        jq_source=None,
        ownership=TEMPLATE_OWNERSHIP,
    )
    await guarded(
        store,
        store.upsert_attachment,
        state,
        state + "_m",
        ["a"],
        {},
        {},
        template_id=state + "_m",
        effective_schema=schema,
    )

    op_id = f"op-1:{state}"
    subject = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
    applied, data, seq, skipped = await store.apply_ops(
        state,
        subject,
        [{"op": "set_by_key", "path": ["a", "items"], "key_field": "id", "value": {"id": 1}}],
        op_id=op_id,
        origin=_ORIGIN,
        catalog=CatalogSnapshot(store),
        validate_subject_in_txn=_admit,
    )
    assert applied
    assert seq is not None
    assert skipped == []
    assert data is not None
    assert data["a"]["items"][0]["_trace"]["meta"] == {"source": "source1"}

    read = (await store.read_record_view(state, subject))["data"]
    assert read is not None
    assert read["a"]["items"][0]["id"] == 1

    writes = await store.writes(state, subject, limit=10, before=None)
    assert len(writes) == 1
    assert writes[0]["door"] == "api:conversations-messages"
    assert writes[0]["actor"] == "user-1"
    assert writes[0]["paths"] == [["a", "items"]]

    # a replayed op-id does not re-apply
    replay = await store.apply_ops(
        state, subject, [], op_id=op_id, origin=_ORIGIN, catalog=CatalogSnapshot(store), validate_subject_in_txn=_admit
    )
    assert replay[0] is False


async def test_traced_keyed_write_from_metaless_origin_stamps_null_meta(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    """A writer with no provenance bag (a hook/schedule/api door, or a builtin ``state_*``
    tool) carries ``meta=None``. The ``_trace`` stamp under a traced attach lands and reads
    back with ``_trace.meta`` null and ``_trace.at`` a string.

    The effective schema is the REAL composed one (``inject_trace`` stamps ``_TRACE_SCHEMA``
    onto every object under the tracing attach), so validation runs against the schema the
    platform actually serves — which must admit a null meta object, not just a string."""
    store, state = real_store
    template_body = {
        "kind": "state-template",
        "name": "m",
        "schema": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {"type": "object", "properties": {"id": {"type": "integer"}}},
                }
            },
        },
        "trace": {"enabled": True},
    }
    effective = compose_effective_schema(
        {"type": "object", "properties": {}}, [(validate_template(template_body), ["a"], {})]
    )
    # the composed schema carries the real injected trace schema on the array's items
    assert "_trace" in effective["properties"]["a"]["properties"]["items"]["items"]["properties"]
    await store.upsert_declaration(
        state, "", {}, ["thread"], "thread", None, effective_schema=effective, ownership=STATE_OWNERSHIP
    )
    await store.upsert_template(
        state + "_m",
        {**template_body, "name": state + "_m"},
        None,
        programs={},
        jq_source=None,
        ownership=TEMPLATE_OWNERSHIP,
    )
    await guarded(
        store,
        store.upsert_attachment,
        state,
        state + "_m",
        ["a"],
        {},
        {},
        template_id=state + "_m",
        effective_schema=effective,
    )

    # the shape a builtin ``state_*`` tool produces (WriteOrigin meta=None), completed by
    # the hook door: meta/run/turn/inbound all null, only ``at`` and ``door`` stamped
    origin = CompletedOrigin(consumer="state_apply", meta=None, door="hook")
    subject = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
    applied, data, seq, skipped = await store.apply_ops(
        state,
        subject,
        [{"op": "set_by_key", "path": ["a", "items"], "key_field": "id", "value": {"id": 1}}],
        op_id=f"op-1:{state}",
        origin=origin,
        catalog=CatalogSnapshot(store),
        validate_subject_in_txn=_admit,
    )
    assert applied
    assert seq is not None
    assert skipped == []
    assert data is not None
    trace = data["a"]["items"][0]["_trace"]
    assert trace["meta"] is None
    assert isinstance(trace["at"], str)

    read = (await store.read_record_view(state, subject))["data"]
    assert read is not None
    assert read["a"]["items"][0]["_trace"]["meta"] is None


async def test_composing_shape_refused(real_store: tuple[PostgresStatesStore, str]) -> None:
    from tai42_contract.states.errors import RegimeViolationError

    store, state = real_store
    schema = {"type": "object", "properties": {"a": {"type": "object", "properties": {"items": {"type": "array"}}}}}
    await store.upsert_declaration(
        state, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    await store.upsert_template(
        state + "_m",
        {
            "kind": "state-template",
            "name": state + "_m",
            "schema": {"type": "object"},
            "regimes": [{"path": ["items"], "regime": "composing"}],
        },
        None,
        programs={},
        jq_source=None,
        ownership=TEMPLATE_OWNERSHIP,
    )
    await guarded(
        store,
        store.upsert_attachment,
        state,
        state + "_m",
        ["a"],
        {},
        {},
        template_id=state + "_m",
        effective_schema=schema,
    )
    subject = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
    with pytest.raises(RegimeViolationError):
        await store.apply_ops(
            state,
            subject,
            [{"op": "set", "path": ["a", "items"], "value": []}],
            op_id=None,
            origin=_ORIGIN,
            catalog=CatalogSnapshot(store),
            validate_subject_in_txn=_admit,
        )


async def test_fold_switch_lands_old_key_on_survivor_and_search(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    store, state = real_store
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    await store.upsert_declaration(
        state, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    s1 = StateSubject(target_kind="agent", target_name="a", kind="thread", key="old")
    s2 = StateSubject(target_kind="agent", target_name="a", kind="thread", key="new")
    # the survivor holds its OWN record before the fold — ``switch`` keeps it and drops s1
    await store.replace(
        state, s2, {"n": 2}, origin=_ORIGIN, catalog=CatalogSnapshot(store), validate_subject_in_txn=_admit
    )
    await store.replace(
        state, s1, {"n": 1}, origin=_ORIGIN, catalog=CatalogSnapshot(store), validate_subject_in_txn=_admit
    )
    await store.fold_subject(
        state, s1, s2, "switch", origin=_ORIGIN, catalog=CatalogSnapshot(store), validate_subjects_in_txn=_admit
    )
    # a read via the OLD key lands on the surviving record (the survivor's data, its subject)
    view = await store.read_record_view(state, s1)
    assert view is not None
    assert view["canonical_subject"].key == "new"
    assert view["data"] == {"n": 2}
    read = (await store.read_record_view(state, s1))["data"]
    assert read == {"n": 2}
    # content search finds the survivor under its own key …
    rows = await store.search_records(state, {"n": 2}, limit=10, cursor=None)
    assert any(r["subject_key"] == "new" for r in rows)
    # … and the DROPPED source record's data is gone entirely
    assert await store.search_records(state, {"n": 1}, limit=10, cursor=None) == []


async def test_fold_merge_moves_absent_members(real_store: tuple[PostgresStatesStore, str]) -> None:
    store, state = real_store
    schema = {"type": "object", "properties": {"x": {"type": "string"}, "y": {"type": "string"}}}
    await store.upsert_declaration(
        state, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    s1 = StateSubject(target_kind="agent", target_name="a", kind="thread", key="old")
    s2 = StateSubject(target_kind="agent", target_name="a", kind="thread", key="new")
    await store.replace(
        state,
        s1,
        {"x": "from-old", "y": "old-loses"},
        origin=_ORIGIN,
        catalog=CatalogSnapshot(store),
        validate_subject_in_txn=_admit,
    )
    await store.replace(
        state, s2, {"y": "new-wins"}, origin=_ORIGIN, catalog=CatalogSnapshot(store), validate_subject_in_txn=_admit
    )
    report = await store.fold_subject(
        state, s1, s2, "merge", origin=_ORIGIN, catalog=CatalogSnapshot(store), validate_subjects_in_txn=_admit
    )
    # only the member the survivor LACKED moves; the survivor wins the shared member
    assert report["merged_members"] == ["x"]
    merged = {"x": "from-old", "y": "new-wins"}
    read_new = (await store.read_record_view(state, s2))["data"]
    assert read_new == merged
    read_old = (await store.read_record_view(state, s1))["data"]  # old key resolves to the survivor
    assert read_old == merged


async def test_fold_switch_into_empty_survivor_leaves_no_record(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    store, state = real_store
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    await store.upsert_declaration(
        state, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    s1 = StateSubject(target_kind="agent", target_name="a", kind="thread", key="old")
    s2 = StateSubject(target_kind="agent", target_name="a", kind="thread", key="new")
    await store.replace(
        state, s1, {"n": 1}, origin=_ORIGIN, catalog=CatalogSnapshot(store), validate_subject_in_txn=_admit
    )
    # switch into a survivor that has NO record: s1's record is dropped and none is created
    await store.fold_subject(
        state, s1, s2, "switch", origin=_ORIGIN, catalog=CatalogSnapshot(store), validate_subjects_in_txn=_admit
    )
    assert (await store.read_record_view(state, s1))["data"] is None
    assert (await store.read_record_view(state, s2))["data"] is None
    assert await store.list_subjects(state, kind=None, limit=10, cursor=None) == []


async def test_list_and_search_page_over_full_subject_identity(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    store, state = real_store
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    await store.upsert_declaration(
        state, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    # two DIFFERENT targets share ONE subject key — the boundary a (kind, key)-only keyset
    # dropped. With page size 1 every row must be walked exactly once.
    sa = StateSubject(target_kind="agent", target_name="a", kind="thread", key="same")
    sb = StateSubject(target_kind="agent", target_name="b", kind="thread", key="same")
    await store.replace(
        state, sa, {"n": 1}, origin=_ORIGIN, catalog=CatalogSnapshot(store), validate_subject_in_txn=_admit
    )
    await store.replace(
        state, sb, {"n": 2}, origin=_ORIGIN, catalog=CatalogSnapshot(store), validate_subject_in_txn=_admit
    )

    def _next(rows: list[dict]) -> str:
        last = rows[-1]
        return make_cursor(last["target_kind"], last["target_name"], last["subject_kind"], last["subject_key"])

    listed: list[tuple[str, str]] = []
    cursor: str | None = None
    while True:
        rows = await store.list_subjects(state, kind=None, limit=1, cursor=cursor)
        if not rows:
            break
        listed.extend((r["target_name"], r["subject_key"]) for r in rows)
        cursor = _next(rows)
    assert listed == [("a", "same"), ("b", "same")]

    searched: list[tuple[str, str]] = []
    cursor = None
    while True:
        rows = await store.search_records(state, {}, limit=1, cursor=cursor)
        if not rows:
            break
        searched.extend((r["target_name"], r["subject_key"]) for r in rows)
        cursor = _next(rows)
    assert searched == [("a", "same"), ("b", "same")]


async def test_threaded_conn_makes_the_record_write_and_the_attach_atomic(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    # A write threaded onto ``begin()``'s connection joins that transaction. Here a
    # record write and an attach write run on the shared connection and the transaction rolls
    # back — BOTH must vanish. Were ``apply_ops`` to open its own connection (the bug), the
    # record write would commit independently and survive the rollback.
    store, state = real_store
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    await store.upsert_declaration(
        state, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    await store.upsert_template(
        state + "_m",
        {"kind": "state-template", "name": state + "_m", "schema": {"type": "object"}},
        None,
        programs={},
        jq_source=None,
        ownership=TEMPLATE_OWNERSHIP,
    )
    subject = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
    await store.apply_ops(
        state,
        subject,
        [{"op": "set", "path": ["n"], "value": 1}],
        op_id=None,
        origin=_ORIGIN,
        catalog=CatalogSnapshot(store),
        validate_subject_in_txn=_admit,
    )

    class _RollbackError(Exception):
        pass

    async def _write_then_rollback() -> None:
        async with store.begin() as conn:
            await store.apply_ops(
                state,
                subject,
                [{"op": "set", "path": ["n"], "value": 9}],
                op_id=None,
                origin=_ORIGIN,
                catalog=CatalogSnapshot(store),
                validate_subject_in_txn=_admit,
                conn=conn,
            )
            await guarded(
                store,
                store.upsert_attachment,
                state,
                state + "_m",
                ["x"],
                {},
                {},
                template_id=state + "_m",
                effective_schema=schema,
                conn=conn,
            )
            raise _RollbackError

    with pytest.raises(_RollbackError):
        await _write_then_rollback()

    read = (await store.read_record_view(state, subject))["data"]
    assert read == {"n": 1}  # the threaded record write rolled back with the transaction
    assert await store.get_attachment(state, state + "_m") is None

    # positive control: the same writes on the shared connection COMMIT together.
    async with store.begin() as conn:
        await store.apply_ops(
            state,
            subject,
            [{"op": "set", "path": ["n"], "value": 9}],
            op_id=None,
            origin=_ORIGIN,
            catalog=CatalogSnapshot(store),
            validate_subject_in_txn=_admit,
            conn=conn,
        )
        await guarded(
            store,
            store.upsert_attachment,
            state,
            state + "_m",
            ["x"],
            {},
            {},
            template_id=state + "_m",
            effective_schema=schema,
            conn=conn,
        )
    read = (await store.read_record_view(state, subject))["data"]
    assert read == {"n": 9}
    assert await store.get_attachment(state, state + "_m") is not None


async def test_a_read_on_the_threaded_conn_sees_an_in_flight_write(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    # Read-your-writes: a read threaded onto ``begin()``'s connection sees that
    # transaction's own uncommitted write; a read on a fresh connection does NOT — proving
    # an attach reconciler reading through the handle sees its own in-flight merges.
    store, state = real_store
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    await store.upsert_declaration(
        state, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    subject = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
    await store.apply_ops(
        state,
        subject,
        [{"op": "set", "path": ["n"], "value": 1}],
        op_id=None,
        origin=_ORIGIN,
        catalog=CatalogSnapshot(store),
        validate_subject_in_txn=_admit,
    )

    async with store.begin() as conn:
        await store.apply_ops(
            state,
            subject,
            [{"op": "set", "path": ["n"], "value": 9}],
            op_id=None,
            origin=_ORIGIN,
            catalog=CatalogSnapshot(store),
            validate_subject_in_txn=_admit,
            conn=conn,
        )
        on_txn = await store.read_record_view(state, subject, conn=conn)
        off_txn = await store.read_record_view(state, subject)
        rows_on = await store.list_subjects(state, kind=None, limit=10, cursor=None, conn=conn)
        assert on_txn is not None
        assert on_txn["data"] == {"n": 9}  # the transaction's own uncommitted write
        assert off_txn is not None
        assert off_txn["data"] == {"n": 1}  # a fresh connection cannot see it yet
        assert len(rows_on) == 1


async def test_a_keyed_op_on_the_threaded_conn_closes_a_composing_record(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    # A record under a ``composing`` write regime is closed with a KEYED op on the attach
    # transaction — exactly what a reconciler's ``apply`` does — while a whole-path ``set``
    # (what ``merge`` emits) is refused. Proves the composing close works on real Postgres.
    from tai42_contract.states.errors import RegimeViolationError

    store, state = real_store
    template = state + "_m"
    frag = {
        "type": "object",
        "properties": {
            "entries": {
                "type": "array",
                "items": {"type": "object", "properties": {"id": {"type": "integer"}, "closed": {"type": "boolean"}}},
            }
        },
    }
    await store.upsert_declaration(
        state, "", frag, ["thread"], "thread", None, effective_schema=frag, ownership=STATE_OWNERSHIP
    )
    await store.upsert_template(
        template,
        {
            "kind": "state-template",
            "name": template,
            "schema": frag,
            "regimes": [{"path": ["entries"], "regime": "composing"}],
        },
        None,
        programs={},
        jq_source=None,
        ownership=TEMPLATE_OWNERSHIP,
    )
    await guarded(
        store, store.upsert_attachment, state, template, [], {}, {}, template_id=template, effective_schema=frag
    )
    subject = StateSubject(target_kind="agent", target_name="a", kind="thread", key="led1")
    await store.apply_ops(
        state,
        subject,
        [{"op": "set_by_key", "path": ["entries"], "key_field": "id", "value": {"id": 1}}],
        op_id=None,
        origin=_ORIGIN,
        catalog=CatalogSnapshot(store),
        validate_subject_in_txn=_admit,
    )

    async with store.begin() as conn:
        with pytest.raises(RegimeViolationError):
            await store.apply_ops(
                state,
                subject,
                [{"op": "set", "path": ["entries"], "value": [{"id": 1, "closed": True}]}],
                op_id=None,
                origin=_ORIGIN,
                catalog=CatalogSnapshot(store),
                validate_subject_in_txn=_admit,
                conn=conn,
            )
    async with store.begin() as conn:
        await store.apply_ops(
            state,
            subject,
            [{"op": "set_by_key", "path": ["entries"], "key_field": "id", "value": {"id": 1, "closed": True}}],
            op_id=None,
            origin=_ORIGIN,
            catalog=CatalogSnapshot(store),
            validate_subject_in_txn=_admit,
            conn=conn,
        )
    read = (await store.read_record_view(state, subject))["data"]
    assert read == {"entries": [{"id": 1, "closed": True}]}


async def test_a_template_replace_and_its_declaration_bumps_land_together(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    store, state = real_store
    template = state + "_m"
    schema = {"type": "object", "properties": {"a": {"type": "object"}}}
    await store.upsert_declaration(
        state, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    await store.upsert_template(
        template,
        {"kind": "state-template", "name": template, "schema": {}},
        None,
        programs={},
        jq_source=None,
        ownership=TEMPLATE_OWNERSHIP,
    )
    await guarded(
        store, store.upsert_attachment, state, template, ["a"], {}, {}, template_id=template, effective_schema=schema
    )
    template_before, declaration_before = await store.template_version(template), await store.declaration_version(state)
    assert template_before is not None
    assert declaration_before is not None
    before = (template_before, declaration_before)
    async with store.begin() as conn:
        await store.lock_declarations([state], conn=conn)
        await store.upsert_template(
            template,
            {"kind": "state-template", "name": template, "schema": {"x": 1}},
            None,
            conn=conn,
            programs={},
            jq_source=None,
            ownership=TEMPLATE_OWNERSHIP,
        )
        await guarded(store, None, state, effective_schema=schema, conn=conn)
        # A concurrent reader on its own connection sees neither change until the commit.
        assert (await store.template_version(template), await store.declaration_version(state)) == before
    template_after, declaration_after = await store.template_version(template), await store.declaration_version(state)
    assert template_after is not None
    assert declaration_after is not None
    assert template_after > template_before
    assert declaration_after > declaration_before


async def test_a_deleted_and_recreated_row_never_repeats_its_version(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    store, state = real_store
    template = state + "_m"
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    await store.upsert_declaration(
        state, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    await store.upsert_template(
        template,
        {"kind": "state-template", "name": template, "schema": {}},
        None,
        programs={},
        jq_source=None,
        ownership=TEMPLATE_OWNERSHIP,
    )
    declaration_first, template_first = await store.declaration_version(state), await store.template_version(template)
    assert declaration_first is not None
    assert template_first is not None
    assert await store.delete_declaration(state)
    await store.remove_templates([template])
    await store.upsert_declaration(
        state, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    await store.upsert_template(
        template,
        {"kind": "state-template", "name": template, "schema": {}},
        None,
        programs={},
        jq_source=None,
        ownership=TEMPLATE_OWNERSHIP,
    )
    declaration_again, template_again = await store.declaration_version(state), await store.template_version(template)
    assert declaration_again is not None
    assert template_again is not None
    assert declaration_again > declaration_first
    assert template_again > template_first


async def test_every_named_declarations_version_reads_in_one_statement(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    store, state = real_store
    other = state + "_other"
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    await store.upsert_declaration(
        state, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    await store.upsert_declaration(
        other, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    try:
        versions = await store.declaration_versions([state, other, state + "_absent"])
        assert versions == {
            state: await store.declaration_version(state),
            other: await store.declaration_version(other),
        }
        assert await store.declaration_versions([]) == {}
    finally:
        assert await store.delete_declaration(other)


async def test_a_projected_write_lands_only_on_an_unmoved_base(real_store: tuple[PostgresStatesStore, str]) -> None:
    from tai42_skeleton.states.store.writes import ProjectedWrite

    store, state = real_store
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    await store.upsert_declaration(
        state, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    subject = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
    version = await store.declaration_version(state)
    assert version is not None
    write = ProjectedWrite(op_id=f"cas-1:{state}", paths=[["n"]], origin=_ORIGIN, ledger=True, row=True)
    async with store.begin() as conn:
        landed, seq = await store.write_projected(
            state, subject, version=version, base_seq=None, document={"n": 1}, writes=[write], conn=conn
        )
    assert landed is True
    view = await store.read_record_view(state, subject)
    assert view is not None
    assert view["data"] == {"n": 1}
    assert view["seq"] == seq
    stale = ProjectedWrite(op_id=f"cas-2:{state}", paths=[["n"]], origin=_ORIGIN, ledger=True, row=True)
    async with store.begin() as conn:
        moved = await store.write_projected(
            state, subject, version=version, base_seq=None, document={"n": 2}, writes=[stale], conn=conn
        )
    assert moved == (False, None)
    view = await store.read_record_view(state, subject)
    assert view is not None
    assert view["data"] == {"n": 1}
    assert not await store.op_applied(state, subject, f"cas-2:{state}")  # the savepoint rolled the ledger insert back


def _thread(key: str) -> StateSubject:
    return StateSubject(target_kind="agent", target_name="a", kind="thread", key=key)


async def _declare(store: PostgresStatesStore, state: str) -> int:
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    await store.upsert_declaration(
        state, "", schema, ["thread"], "thread", None, effective_schema=schema, ownership=STATE_OWNERSHIP
    )
    version = await store.declaration_version(state)
    assert version is not None
    return version


async def _apply(
    store: PostgresStatesStore, state: str, key: str, ops: Any, *, op_id: str | None = None
) -> tuple[bool, dict[str, Any] | None]:
    applied, data, _seq, _skipped = await store.apply_ops(
        state,
        _thread(key),
        ops,
        op_id=op_id,
        origin=_ORIGIN,
        catalog=CatalogSnapshot(store),
        validate_subject_in_txn=_admit,
    )
    return applied, data


async def _merge(store: PostgresStatesStore, state: str, old: str, new: str) -> None:
    await store.fold_subject(
        state,
        _thread(old),
        _thread(new),
        "merge",
        origin=_ORIGIN,
        catalog=CatalogSnapshot(store),
        validate_subjects_in_txn=_admit,
    )


async def test_programs_run_at_once_on_one_subject_each_count_from_the_last(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    store, state = real_store
    version = await _declare(store, state)

    async def _count(document: dict[str, Any] | None) -> list[dict[str, Any]]:
        n = (document or {}).get("n", 0)
        await asyncio.sleep(0.01)
        return [{"op": "set", "path": ["n"], "value": n + 1}]

    await asyncio.gather(*(_apply(store, state, "t1", DerivedOps(version=version, derive=_count)) for _ in range(5)))
    assert (await store.read_record_view(state, _thread("t1")))["data"] == {"n": 5}


async def test_an_op_id_applies_once_per_subject_and_is_a_repeat_after_a_merge(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    store, state = real_store
    await _declare(store, state)
    op_id = f"once:{state}"

    async def _set(key: str, n: int) -> bool:
        return (await _apply(store, state, key, [{"op": "set", "path": ["n"], "value": n}], op_id=op_id))[0]

    assert [await _set("old", 1), await _set("other", 2), await _set("old", 3)] == [True, True, False]
    await _merge(store, state, "old", "new")
    assert [await _set("old", 4), await _set("new", 5)] == [False, False]
    assert (await store.read_record_view(state, _thread("new")))["data"] == {"n": 1}


async def test_a_read_during_a_merge_answers_the_record_before_it_or_after_it(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    store, state = real_store
    await _declare(store, state)
    for turn in range(20):
        old, new = f"old-{turn}", f"new-{turn}"
        await _apply(store, state, old, [{"op": "set", "path": ["n"], "value": turn}])
        merging = asyncio.create_task(_merge(store, state, old, new))
        read = await asyncio.gather(*(store.read_record_view(state, _thread(old)) for _ in range(6)))
        await merging
        assert [view["data"] for view in read] == [{"n": turn}] * 6


async def test_an_erase_leaves_no_link_to_a_survivor_with_no_record(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    store, state = real_store
    await _declare(store, state)
    await _merge(store, state, "old", "new")
    assert len(await store.list_aliases(state)) == 1
    await store.clear_subject(_thread("new"), origin=_ORIGIN)
    assert await store.list_aliases(state) == []


async def test_a_state_kept_for_the_longest_time_does_not_stop_the_clean_up(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    store, state = real_store
    await _declare(store, state)
    await _apply(store, state, "t1", [{"op": "set", "path": ["n"], "value": 1}])
    await execute_store_sql(
        "UPDATE state_declarations SET retention_days = 2147483647 WHERE name = %s",
        (state,),
        component=STATES_COMPONENT,
    )
    await store.prune_expired(None)
    assert (await store.read_record_view(state, _thread("t1")))["data"] == {"n": 1}
    assert await store.prune_ops(2147483647) == 0


async def test_restored_links_point_at_the_survivor(real_store: tuple[PostgresStatesStore, str]) -> None:
    store, state = real_store
    await _declare(store, state)

    async def _admit_persons(_subjects: list[StateSubject]) -> None:
        return None

    def _link(old: str, new: str) -> dict[str, str]:
        return {
            "target_kind": "agent",
            "target_name": "a",
            "alias_kind": "thread",
            "alias_key": old,
            "canonical_kind": "thread",
            "canonical_key": new,
            "mode": "switch",
        }

    async def _restore(*rows: dict[str, str]) -> list[str]:
        outcome = await store.restore_aliases(state, list(rows), admit_persons_in_txn=_admit_persons, overwrite=False)
        return outcome.refused

    await _apply(store, state, "live", [{"op": "set", "path": ["n"], "value": 1}])
    assert await _restore(_link("a", "b")) == []
    refused = await _restore(_link("b", "c"), _link("live", "c"))
    assert len(refused) == 1
    links = {row["alias_key"]: row["canonical_key"] for row in await store.list_aliases(state)}
    assert links == {"a": "c", "b": "c"}
