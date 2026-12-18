"""A REAL Postgres exercise of the subject-keyed store: subject-column read/apply, the
``_trace`` stamp under a traced attach, the ``state_writes`` ledger row with the completed
origin + touched paths, subject fold/alias resolution, and content search.

This needs real Postgres semantics (jsonb ``@>``, ``clock_timestamp()``, row locks) — there
is no fake here. It is OPT-IN: set ``TAI42_SKELETON_REAL_PG=1`` and point
``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres. Without the opt-in the test SKIPS VISIBLY
with a clear reason (never a silent skip)."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from typing import LiteralString

import pytest
from tai42_contract.states.models import CompletedOrigin, StateSubject
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import apply_migrations, component_store_settings
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.states.db import STATES_COMPONENT, states_entry
from tai42_skeleton.states.service.catalog import CatalogSnapshot
from tai42_skeleton.states.store import PostgresStatesStore, make_cursor
from tai42_skeleton.states.templates import compose_effective_schema, validate_template

from .guarded_writes import guarded

pytestmark = pytest.mark.integration

_OPT_IN_ENV = "TAI42_SKELETON_REAL_PG"

_ORIGIN = CompletedOrigin(
    consumer="consumer-x",
    meta={"source": "source1"},
    run_id="run1",
    door="conversation",
    actor="user-1",
    turn_id="turn-1",
    inbound_id="inb-1",
)


async def _admit(subject_kinds, canonical):
    """A permissive in-txn subject check — these store tests isolate the store, not admission."""
    return None


async def _exec(sql: LiteralString, params: tuple = ()) -> None:
    async with (
        client_ctx(PostgresClient, component_store_settings(STATES_COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        await conn.execute(sql, params)


@pytest.fixture
async def real_store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[PostgresStatesStore, str]]:
    if os.environ.get(_OPT_IN_ENV) not in ("1", "true", "True"):
        pytest.skip(
            f"real-Postgres states store test is opt-in: set {_OPT_IN_ENV}=1 and point the "
            "TAI_DATABASE_DEFAULT_PG_* env at a live Postgres to run it (needs jsonb + row locking — no fake)"
        )
    reset_all_settings()
    await apply_migrations([states_entry()])
    state = f"st_{uuid.uuid4().hex[:12]}"
    yield PostgresStatesStore(), state
    # Every row this run wrote is scoped by the unique ``state``: state-columned tables
    # delete on ``state``; the two GLOBAL ledgers with no ``state`` column — the applied-op
    # ledger (op-ids suffixed with the unique ``state``) and the template table (named
    # ``state + "_m"``) — delete on that suffix/name, so a re-run starts clean.
    await _exec("DELETE FROM state_writes WHERE state = %s", (state,))
    await _exec("DELETE FROM state_subject_aliases WHERE state = %s", (state,))
    await _exec("DELETE FROM state_records WHERE state = %s", (state,))
    await _exec("DELETE FROM state_attachments WHERE state = %s", (state,))
    await _exec("DELETE FROM state_applied_ops WHERE op_id LIKE %s", (f"%:{state}",))
    await _exec("DELETE FROM state_templates WHERE name = %s", (state + "_m",))
    await _exec("DELETE FROM state_outbox WHERE states @> ARRAY[%s]::text[]", (state,))
    await _exec("DELETE FROM state_declarations WHERE name = %s", (state,))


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
    await store.upsert_declaration(state, "", schema, ["thread"], "thread", None, effective_schema=schema)
    await store.upsert_template(
        state + "_m",
        {"kind": "state-template", "name": state + "_m", "schema": {"type": "object"}, "trace": {"enabled": True}},
        None,
    )
    await guarded(store, store.upsert_attachment, state, state + "_m", ["a"], {}, {}, effective_schema=schema)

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

    read, _rseq = await store.read_record(state, subject)
    assert read is not None
    assert read["a"]["items"][0]["id"] == 1

    writes = await store.writes(state, subject, limit=10, cursor=None)
    assert len(writes) == 1
    assert writes[0]["door"] == "conversation"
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
    await store.upsert_declaration(state, "", {}, ["thread"], "thread", None, effective_schema=effective)
    await store.upsert_template(state + "_m", {**template_body, "name": state + "_m"}, None)
    await guarded(store, store.upsert_attachment, state, state + "_m", ["a"], {}, {}, effective_schema=effective)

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

    read, _rseq = await store.read_record(state, subject)
    assert read is not None
    assert read["a"]["items"][0]["_trace"]["meta"] is None


async def test_composing_shape_refused(real_store: tuple[PostgresStatesStore, str]) -> None:
    from tai42_contract.states.errors import RegimeViolationError

    store, state = real_store
    schema = {"type": "object", "properties": {"a": {"type": "object", "properties": {"items": {"type": "array"}}}}}
    await store.upsert_declaration(state, "", schema, ["thread"], "thread", None, effective_schema=schema)
    await store.upsert_template(
        state + "_m",
        {
            "kind": "state-template",
            "name": state + "_m",
            "schema": {"type": "object"},
            "regimes": [{"path": ["items"], "regime": "composing"}],
        },
        None,
    )
    await guarded(store, store.upsert_attachment, state, state + "_m", ["a"], {}, {}, effective_schema=schema)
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
    await store.upsert_declaration(state, "", schema, ["thread"], "thread", None, effective_schema=schema)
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
    read, _seq = await store.read_record(state, s1)
    assert read == {"n": 2}
    # content search finds the survivor under its own key …
    rows = await store.search_records(state, {"n": 2}, limit=10, cursor=None)
    assert any(r["subject_key"] == "new" for r in rows)
    # … and the DROPPED source record's data is gone entirely
    assert await store.search_records(state, {"n": 1}, limit=10, cursor=None) == []


async def test_fold_merge_moves_absent_members(real_store: tuple[PostgresStatesStore, str]) -> None:
    store, state = real_store
    schema = {"type": "object", "properties": {"x": {"type": "string"}, "y": {"type": "string"}}}
    await store.upsert_declaration(state, "", schema, ["thread"], "thread", None, effective_schema=schema)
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
    read_new, _s = await store.read_record(state, s2)
    assert read_new == merged
    read_old, _s2 = await store.read_record(state, s1)  # old key resolves to the survivor
    assert read_old == merged


async def test_fold_switch_into_empty_survivor_leaves_no_record(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    store, state = real_store
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    await store.upsert_declaration(state, "", schema, ["thread"], "thread", None, effective_schema=schema)
    s1 = StateSubject(target_kind="agent", target_name="a", kind="thread", key="old")
    s2 = StateSubject(target_kind="agent", target_name="a", kind="thread", key="new")
    await store.replace(
        state, s1, {"n": 1}, origin=_ORIGIN, catalog=CatalogSnapshot(store), validate_subject_in_txn=_admit
    )
    # switch into a survivor that has NO record: s1's record is dropped and none is created
    await store.fold_subject(
        state, s1, s2, "switch", origin=_ORIGIN, catalog=CatalogSnapshot(store), validate_subjects_in_txn=_admit
    )
    assert (await store.read_record(state, s1))[0] is None
    assert (await store.read_record(state, s2))[0] is None
    assert await store.list_subjects(state, kind=None, limit=10, cursor=None) == []


async def test_list_and_search_page_over_full_subject_identity(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    store, state = real_store
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    await store.upsert_declaration(state, "", schema, ["thread"], "thread", None, effective_schema=schema)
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
    await store.upsert_declaration(state, "", schema, ["thread"], "thread", None, effective_schema=schema)
    await store.upsert_template(
        state + "_m", {"kind": "state-template", "name": state + "_m", "schema": {"type": "object"}}, None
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
                store, store.upsert_attachment, state, state + "_m", ["x"], {}, {}, effective_schema=schema, conn=conn
            )
            raise _RollbackError

    with pytest.raises(_RollbackError):
        await _write_then_rollback()

    read, _seq = await store.read_record(state, subject)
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
            store, store.upsert_attachment, state, state + "_m", ["x"], {}, {}, effective_schema=schema, conn=conn
        )
    read, _seq = await store.read_record(state, subject)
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
    await store.upsert_declaration(state, "", schema, ["thread"], "thread", None, effective_schema=schema)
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
    await store.upsert_declaration(state, "", frag, ["thread"], "thread", None, effective_schema=frag)
    await store.upsert_template(
        template,
        {
            "kind": "state-template",
            "name": template,
            "schema": frag,
            "regimes": [{"path": ["entries"], "regime": "composing"}],
        },
        None,
    )
    await guarded(store, store.upsert_attachment, state, template, [], {}, {}, effective_schema=frag)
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
    read, _seq = await store.read_record(state, subject)
    assert read == {"entries": [{"id": 1, "closed": True}]}


async def test_a_template_replace_and_its_declaration_bumps_land_together(
    real_store: tuple[PostgresStatesStore, str],
) -> None:
    store, state = real_store
    template = state + "_m"
    schema = {"type": "object", "properties": {"a": {"type": "object"}}}
    await store.upsert_declaration(state, "", schema, ["thread"], "thread", None, effective_schema=schema)
    await store.upsert_template(template, {"kind": "state-template", "name": template, "schema": {}}, None)
    await guarded(store, store.upsert_attachment, state, template, ["a"], {}, {}, effective_schema=schema)
    template_before, declaration_before = await store.template_version(template), await store.declaration_version(state)
    assert template_before is not None
    assert declaration_before is not None
    before = (template_before, declaration_before)
    async with store.begin() as conn:
        await store.lock_declarations([state], conn=conn)
        await store.upsert_template(
            template, {"kind": "state-template", "name": template, "schema": {"x": 1}}, None, conn=conn
        )
        await guarded(
            store, store.update_attachment_parameters, state, template, {"p": 1}, effective_schema=schema, conn=conn
        )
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
    await store.upsert_declaration(state, "", schema, ["thread"], "thread", None, effective_schema=schema)
    await store.upsert_template(template, {"kind": "state-template", "name": template, "schema": {}}, None)
    declaration_first, template_first = await store.declaration_version(state), await store.template_version(template)
    assert declaration_first is not None
    assert template_first is not None
    assert await store.delete_declaration(state)
    assert await store.delete_template(template)
    await store.upsert_declaration(state, "", schema, ["thread"], "thread", None, effective_schema=schema)
    await store.upsert_template(template, {"kind": "state-template", "name": template, "schema": {}}, None)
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
    await store.upsert_declaration(state, "", schema, ["thread"], "thread", None, effective_schema=schema)
    await store.upsert_declaration(other, "", schema, ["thread"], "thread", None, effective_schema=schema)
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
    await store.upsert_declaration(state, "", schema, ["thread"], "thread", None, effective_schema=schema)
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
    assert not await store.op_applied(f"cas-2:{state}")  # the savepoint rolled the ledger insert back
