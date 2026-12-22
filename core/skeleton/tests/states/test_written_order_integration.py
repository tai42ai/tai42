"""Every document the state store hands back, on real Postgres: its members stand in the order they were written.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from psycopg.errors import UntranslatableCharacter
from tai42_contract.states.models import CompletedOrigin, StateSubject
from tai42_kit.db import apply_migrations
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.states.db import states_entry
from tai42_skeleton.states.service.catalog import CatalogSnapshot
from tai42_skeleton.states.store import PostgresStatesStore
from tai42_skeleton.states.store.migrations import RecordMigration
from tai42_skeleton.states.store.writes import ProjectedWrite

from .._env_gated_tiers import require_real_pg
from .._written_order import DOCUMENT, FORM, written
from .guarded_writes import guarded, redeclare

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
    await apply_migrations([states_entry()])
    store, state = PostgresStatesStore(), f"st_{uuid.uuid4().hex[:12]}"
    await store.upsert_declaration(state, "", _OPEN, ["thread"], "thread", None)
    yield store, state
    await store.delete_declaration(state)
    await store.delete_template(f"{state}_t")


async def test_a_declarations_schemas_read_back_as_written(declared: tuple[PostgresStatesStore, str]) -> None:
    store, state = declared
    effective = {**FORM, "$comment": "composed"}

    await store.upsert_declaration(state, "", FORM, ["thread"], "thread", None, effective_schema=effective)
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
    await store.upsert_template(f"{state}_t", body, None)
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

    await guarded(store, store.upsert_attachment, state, template, ["a"], DOCUMENT, FORM, effective_schema=_OPEN)
    assert await held() == [written(DOCUMENT), written(FORM)]
    await guarded(store, store.update_attachment_parameters, state, template, FORM, effective_schema=_OPEN)
    assert await held() == [written(FORM), written(FORM)]
    await guarded(store, store.update_attachment_declarations, state, template, DOCUMENT, effective_schema=_OPEN)
    assert await held() == [written(FORM), written(DOCUMENT)]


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
    data, _seq = await store.read_record(state, _SUBJECT)
    assert written(data) == written(DOCUMENT)


@pytest.mark.parametrize("write", _WRITES)
async def test_a_record_holding_a_nul_character_is_refused(
    declared: tuple[PostgresStatesStore, str], write: _Write
) -> None:
    store, state = declared
    with pytest.raises(UntranslatableCharacter):
        await write(store, state, {"schema": FORM, "note": "cut\x00off"})
