"""Every document the state store hands back, on real Postgres: its members stand in the order they were written, and
one whose text is refused is not stored.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.states.models import CompletedOrigin, StateSubject
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.states.service.catalog import CatalogSnapshot
from tai42_skeleton.states.store import PostgresStatesStore
from tai42_skeleton.states.store.migrations import RecordMigration
from tai42_skeleton.states.store.writes import ProjectedWrite

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains
from .._refused_text import each_refused_text
from .._written_order import DOCUMENT, FORM, written
from .guarded_writes import guarded, redeclare
from .owned_rows import STATE_OWNERSHIP, TEMPLATE_OWNERSHIP

pytestmark = pytest.mark.integration

_ORIGIN = CompletedOrigin(door="api:tools", actor="user-1")
_OPEN = {"type": "object"}
_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
_OTHER = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t2")


async def _admit(subject_kinds: list[str], canonical: StateSubject) -> None:
    """Every subject is admitted."""


async def _admit_persons(persons: list[StateSubject]) -> None:
    """Every person is admitted."""


@pytest.fixture
async def declared() -> AsyncIterator[tuple[PostgresStatesStore, str]]:
    """The store and an open state declared in it."""
    require_real_pg("a json column's member order")
    reset_all_settings()
    await apply_platform_chains()
    store, state = PostgresStatesStore(), f"st_{uuid.uuid4().hex[:12]}"
    await store.upsert_declaration(state, "", _OPEN, ["thread"], "thread", None, ownership=STATE_OWNERSHIP)
    yield store, state
    await store.delete_declaration(state)
    await store.remove_templates([f"{state}_t"])


async def test_a_declarations_schemas_read_back_as_written(declared: tuple[PostgresStatesStore, str]) -> None:
    store, state = declared
    effective = {**FORM, "$comment": "composed"}

    await store.upsert_declaration(
        state, "", FORM, ["thread"], "thread", None, effective_schema=effective, ownership=STATE_OWNERSHIP
    )
    row = await store.get_declaration(state)
    assert row is not None
    assert [written(row["schema"]), written(row["effective_schema"])] == [written(FORM), written(effective)]

    await redeclare(store, state, _OPEN)
    await redeclare(store, state, FORM, effective_schema=effective)
    row = await store.get_declaration(state)
    assert row is not None
    assert [written(row["schema"]), written(row["effective_schema"])] == [written(FORM), written(effective)]


async def test_a_templates_body_reads_back_as_written(declared: tuple[PostgresStatesStore, str]) -> None:
    store, state = declared
    body = {"name": f"{state}_t", "kind": "state-template", "schema": FORM}
    await store.upsert_template(f"{state}_t", body, None, programs={}, jq_source=None, ownership=TEMPLATE_OWNERSHIP)
    row = await store.get_template(f"{state}_t")
    assert row is not None
    assert written(row["body"]) == written(body)


async def test_an_attachments_values_read_back_as_written(declared: tuple[PostgresStatesStore, str]) -> None:
    store, state = declared
    template = f"{state}_t"

    async def held() -> list[str]:
        row = await store.get_attachment(state, template)
        assert row is not None
        return [written(row["parameters"]), written(row["declarations"])]

    await guarded(
        store,
        store.upsert_attachment,
        state,
        template,
        ["a"],
        DOCUMENT,
        FORM,
        template_id=template,
        effective_schema=_OPEN,
    )
    assert await held() == [written(DOCUMENT), written(FORM)]
    await guarded(store, store.update_attachment_declarations, state, template, DOCUMENT, effective_schema=_OPEN)
    assert await held() == [written(DOCUMENT), written(DOCUMENT)]


@each_refused_text
async def test_a_declaration_whose_text_is_refused_is_not_stored(
    declared: tuple[PostgresStatesStore, str], text: str, refusal: type[Exception]
) -> None:
    store, state = declared
    refused = {**FORM, "title": text}
    before = await store.get_declaration(state)
    for schema, effective in ((refused, FORM), (FORM, refused)):
        with pytest.raises(refusal):
            await store.upsert_declaration(
                f"{state}_new",
                "",
                schema,
                ["thread"],
                "thread",
                None,
                effective_schema=effective,
                ownership=STATE_OWNERSHIP,
            )
        with pytest.raises(refusal):
            await redeclare(store, state, schema, effective_schema=effective)
    assert await store.get_declaration(f"{state}_new") is None
    assert await store.get_declaration(state) == before


@each_refused_text
async def test_a_template_whose_text_is_refused_is_not_stored(
    declared: tuple[PostgresStatesStore, str], text: str, refusal: type[Exception]
) -> None:
    store, state = declared
    body = {"name": f"{state}_t", "kind": "state-template", "schema": FORM}
    with pytest.raises(refusal):
        await store.upsert_template(
            f"{state}_t", {**body, "description": text}, None, programs={}, jq_source=None, ownership=TEMPLATE_OWNERSHIP
        )
    assert await store.get_template(f"{state}_t") is None

    await store.upsert_template(f"{state}_t", body, None, programs={}, jq_source=None, ownership=TEMPLATE_OWNERSHIP)
    before = await store.get_template(f"{state}_t")
    with pytest.raises(refusal):
        await store.upsert_template(
            f"{state}_t", {**body, "description": text}, None, programs={}, jq_source=None, ownership=TEMPLATE_OWNERSHIP
        )
    assert await store.get_template(f"{state}_t") == before


@each_refused_text
async def test_an_attachment_whose_text_is_refused_is_not_stored(
    declared: tuple[PostgresStatesStore, str], text: str, refusal: type[Exception]
) -> None:
    store, state = declared
    template, refused = f"{state}_t", {"note": text}

    async def held() -> tuple[Any, Any]:
        return await store.get_attachment(state, template), await store.get_declaration(state)

    async def attach(parameters: dict[str, Any], declarations: dict[str, Any], effective: dict[str, Any]) -> None:
        await guarded(
            store,
            store.upsert_attachment,
            state,
            template,
            ["a"],
            parameters,
            declarations,
            template_id=template,
            effective_schema=effective,
        )

    async def refuse_each() -> None:
        before = await held()
        for values in ((refused, FORM, _OPEN), (DOCUMENT, refused, _OPEN), (DOCUMENT, FORM, refused)):
            with pytest.raises(refusal):
                await attach(*values)
        assert await held() == before

    await refuse_each()
    assert await store.get_attachment(state, template) is None
    await attach(DOCUMENT, FORM, _OPEN)
    await refuse_each()

    before = await held()
    with pytest.raises(refusal):
        await guarded(store, store.update_attachment_declarations, state, template, refused, effective_schema=FORM)
    assert await held() == before


async def _replace(
    store: PostgresStatesStore, state: str, document: dict[str, Any], subject: StateSubject = _SUBJECT
) -> None:
    await store.replace(
        state, subject, document, origin=_ORIGIN, catalog=CatalogSnapshot(store), validate_subject_in_txn=_admit
    )


async def _apply(store: PostgresStatesStore, state: str, document: dict[str, Any]) -> None:
    await store.apply_ops(
        state,
        _SUBJECT,
        [{"op": "set", "path": [member], "value": value} for member, value in document.items()],
        op_id=None,
        origin=_ORIGIN,
        catalog=CatalogSnapshot(store),
        validate_subject_in_txn=_admit,
    )


async def _write_projected(store: PostgresStatesStore, state: str, document: dict[str, Any]) -> None:
    version = await store.declaration_version(state)
    assert version is not None
    write = ProjectedWrite(op_id=None, paths=[[]], origin=_ORIGIN, ledger=False, row=True)
    async with store.begin() as conn:
        landed, _seq = await store.write_projected(
            state, _SUBJECT, version=version, base_seq=None, document=document, writes=[write], conn=conn
        )
    assert landed


async def _fold(store: PostgresStatesStore, state: str, document: dict[str, Any]) -> None:
    # The survivor holds the last member and the folded record the others, so the merge writes them all.
    *folded, last = document
    await _replace(store, state, {last: document[last]})
    await _replace(store, state, {member: document[member] for member in folded}, _OTHER)
    await store.fold_subject(
        state,
        _OTHER,
        _SUBJECT,
        "merge",
        origin=_ORIGIN,
        catalog=CatalogSnapshot(store),
        validate_subjects_in_txn=_admit,
    )


async def _restore(store: PostgresStatesStore, state: str, document: dict[str, Any]) -> None:
    row = {
        "target_kind": _SUBJECT.target_kind,
        "target_name": _SUBJECT.target_name,
        "subject_kind": _SUBJECT.kind,
        "subject_key": _SUBJECT.key,
        "data": document,
    }
    await store.restore_records(
        state,
        [row],
        origin=_ORIGIN,
        catalog=CatalogSnapshot(store),
        admit_persons_in_txn=_admit_persons,
        overwrite=True,
    )


async def _migrate(store: PostgresStatesStore, state: str, document: dict[str, Any]) -> None:
    async def migrated(row: dict[str, Any]) -> dict[str, Any]:
        return document

    await _replace(store, state, {"n": 1})
    await redeclare(store, state, _OPEN, migration=RecordMigration(program=".", migrate=migrated, origin=_ORIGIN))


_WRITES = [
    pytest.param(_apply, id="apply"),
    pytest.param(_replace, id="replace"),
    pytest.param(_write_projected, id="projected"),
    pytest.param(_fold, id="fold"),
    pytest.param(_restore, id="restore"),
    pytest.param(_migrate, id="migration"),
]
_Write = Callable[[PostgresStatesStore, str, dict[str, Any]], Awaitable[None]]


@pytest.mark.parametrize("write", _WRITES)
async def test_a_record_reads_back_as_written(declared: tuple[PostgresStatesStore, str], write: _Write) -> None:
    store, state = declared
    await write(store, state, DOCUMENT)
    data = (await store.read_record_view(state, _SUBJECT))["data"]
    assert written(data) == written(DOCUMENT)


@each_refused_text
@pytest.mark.parametrize("write", _WRITES)
async def test_a_record_whose_text_is_refused_raises(
    declared: tuple[PostgresStatesStore, str], write: _Write, text: str, refusal: type[Exception]
) -> None:
    store, state = declared
    with pytest.raises(refusal):
        await write(store, state, {"schema": FORM, "note": text})
