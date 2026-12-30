"""A re-declare that migrates its records, through the facet over an in-memory store.

The store's own transaction runs on a real Postgres in ``test_service_migration_integration.py``.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.states.errors import (
    DeclarationInUseError,
    MigrationFailedError,
    MigrationProgramError,
    ValueValidationError,
)
from tai42_contract.states.migration import StateMigration
from tai42_contract.states.models import AttachBody, StateDeclaration, WriteOrigin
from tai42_kit.utils.data import JqBudgetExceededError

from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.states.service import migration as migration_mod

from .fake_service_store import FakeStatesStore, _FakeApp, _subject, _template_doc
from .guarded_writes import guarded

pytestmark = pytest.mark.usefixtures("door_context", "acting_deployment")


@pytest.fixture(autouse=True)
def _bound_app() -> Iterator[None]:
    with tai42_app.bound(_FakeApp()):
        yield


@pytest.fixture
def store() -> FakeStatesStore:
    return FakeStatesStore()


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch, store: FakeStatesStore) -> StatesService:
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    return StatesService(store=store)  # type: ignore[arg-type]


@pytest.fixture
def states(service: StatesService) -> StatesFacet:
    return StatesFacet(SimpleNamespace(_states_service=service))  # type: ignore[arg-type]


def _decl(properties: dict[str, Any], kinds: tuple[str, ...] = ("thread", "case")) -> StateDeclaration:
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    return StateDeclaration(name="notes", schema=schema, subject_kinds=list(kinds), default_subject_kind=kinds[0])


_OLD = {"text": {"type": "string"}, "rank": {"type": "string"}}
_NEW = {"note": {"type": "string"}, "rank": {"type": "integer"}}
_PROGRAM = (
    'if $subject.kind == "case" then {note: ("case " + .text)} else {note: .text} end + {rank: (.rank | tonumber)}'
)


async def _with_records(states: StatesFacet) -> None:
    await states.put_declaration(_decl(_OLD))
    await states.replace("notes", _subject(key="t1"), {"text": "one", "rank": "1"}, origin=WriteOrigin())
    await states.replace("notes", _subject(kind="case", key="c1"), {"text": "two", "rank": "2"}, origin=WriteOrigin())


def _tables(store: FakeStatesStore) -> dict[str, Any]:
    """Everything a refused migration leaves as it was."""
    return copy.deepcopy(
        {"declarations": store.declarations, "records": store.records, "migrations": store.migrations}
    ) | {"ledger": len(store.applied_origins)}


async def test_a_migration_renames_retypes_and_branches_by_subject_kind(
    states: StatesFacet, store: FakeStatesStore
) -> None:
    await _with_records(states)
    before = store.declarations["notes"]["version"]
    ledger = len(store.applied_origins)

    saved = await states.put_declaration(_decl(_NEW), migration=StateMigration(program=_PROGRAM))

    assert saved.migrated == 2
    assert saved.version > before
    first = await states.read("notes", _subject(key="t1"))
    second = await states.read("notes", _subject(kind="case", key="c1"))
    assert first is not None
    assert second is not None
    assert first.data == {"note": "one", "rank": 1}
    assert second.data == {"note": "case two", "rank": 2}
    assert len(store.applied_origins) == ledger + 2
    (entry,) = await states.list_migrations("notes")
    assert (entry.from_version, entry.to_version, entry.records) == (before, saved.version, 2)
    assert entry.program == _PROGRAM
    with pytest.raises(ValueValidationError):
        await states.replace("notes", _subject(key="t2"), {"text": "old shape"}, origin=WriteOrigin())


async def test_the_migrated_writes_carry_the_given_origin(states: StatesFacet, store: FakeStatesStore) -> None:
    await _with_records(states)
    origin = WriteOrigin(consumer="editor")
    await states.put_declaration(_decl(_NEW), migration=StateMigration(program=_PROGRAM), origin=origin)
    assert [o.consumer for o in store.applied_origins[-2:]] == ["editor", "editor"]


async def test_a_migration_rewrites_the_records_of_a_schema_that_does_not_narrow(states: StatesFacet) -> None:
    await _with_records(states)
    saved = await states.put_declaration(_decl(_OLD), migration=StateMigration(program=".text |= ascii_upcase"))
    assert saved.migrated == 2
    record = await states.read("notes", _subject(key="t1"))
    assert record is not None
    assert record.data["text"] == "ONE"


async def test_a_migration_of_a_state_without_records_writes_a_history_row(states: StatesFacet) -> None:
    await states.put_declaration(_decl(_OLD))
    saved = await states.put_declaration(_decl(_NEW), migration=StateMigration(program=_PROGRAM))
    assert saved.migrated == 0
    assert [e.records for e in await states.list_migrations("notes")] == [0]


async def test_the_history_is_newest_first_and_a_plain_re_declare_adds_nothing(states: StatesFacet) -> None:
    await _with_records(states)
    first = await states.put_declaration(_decl(_NEW), migration=StateMigration(program=_PROGRAM))
    plain = await states.put_declaration(_decl({**_NEW, "extra": {"type": "string"}}))
    assert plain.migrated is None
    second = await states.put_declaration(_decl(_NEW), migration=StateMigration(program="."))
    entries = await states.list_migrations("notes")
    assert [e.to_version for e in entries] == [second.version, first.version]
    assert entries[0].from_version == plain.version


async def test_the_history_of_an_undeclared_state_is_not_found(states: StatesFacet) -> None:
    with pytest.raises(RecordOutOfReachError):
        await states.list_migrations("notes")


async def test_a_migration_of_an_undeclared_state_is_refused(states: StatesFacet, store: FakeStatesStore) -> None:
    with pytest.raises(MigrationProgramError, match="'notes' is not declared, so there is nothing to migrate from"):
        await states.put_declaration(_decl(_NEW), migration=StateMigration(program="."))
    assert store.declarations == {}


async def test_a_program_that_does_not_compile_changes_nothing(states: StatesFacet, store: FakeStatesStore) -> None:
    await _with_records(states)
    before = _tables(store)
    with pytest.raises(MigrationProgramError, match="the migration program of state 'notes' does not compile"):
        await states.put_declaration(_decl(_NEW), migration=StateMigration(program=".text | nosuchdef"))
    assert _tables(store) == before


@pytest.mark.parametrize(
    ("program", "reason"),
    [
        pytest.param("empty", "the program emitted no value where exactly one is required", id="no-value"),
        pytest.param("., .", "the program emitted more than one value where exactly one is required", id="two-values"),
        pytest.param(".text", "the program emitted a value that is not a JSON object", id="not-an-object"),
        pytest.param('error("stop")', "stop", id="runtime-error"),
        pytest.param(
            "{note: 5}", "the new schema refuses the migrated document: $.note: 5 is not of type 'string'", id="misfit"
        ),
    ],
)
async def test_a_program_that_fails_on_a_record_changes_nothing(
    states: StatesFacet, store: FakeStatesStore, program: str, reason: str
) -> None:
    await _with_records(states)
    before = _tables(store)
    failing = f'if $subject.kind == "case" then ({program}) else ({_PROGRAM}) end'
    with pytest.raises(MigrationFailedError, match="failed on the record agent/a case/c1: ") as refused:
        await states.put_declaration(_decl(_NEW), migration=StateMigration(program=failing))
    assert _tables(store) == before
    extra = refused.value.extra
    assert extra is not None
    assert extra["subject"] == {"target_kind": "agent", "target_name": "a", "kind": "case", "key": "c1"}
    assert reason in extra["reason"]


async def test_a_program_past_its_budget_changes_nothing(
    states: StatesFacet, store: FakeStatesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _with_records(states)
    before = _tables(store)

    async def _killed(*_args: Any, **_kwargs: Any) -> list[Any]:
        raise JqBudgetExceededError("jq evaluation exceeded 10s (JQ_TIMEOUT_SECONDS); its worker was killed")

    monkeypatch.setattr(migration_mod, "run_jq_bounded", _killed)
    with pytest.raises(MigrationFailedError, match=r"agent/a case/c1: jq evaluation exceeded 10s"):
        await states.put_declaration(_decl(_NEW), migration=StateMigration(program="."))
    assert _tables(store) == before


async def test_a_migration_does_not_remove_a_subject_kind_records_use(
    states: StatesFacet, store: FakeStatesStore
) -> None:
    await _with_records(states)
    before = _tables(store)
    with pytest.raises(DeclarationInUseError, match=r"still has records under subject kind\(s\) \['case'\]"):
        await states.put_declaration(_decl(_NEW, ("thread",)), migration=StateMigration(program=_PROGRAM))
    assert _tables(store) == before


async def test_a_re_declare_keeps_the_fragment_of_an_attachment_saved_while_it_waits(
    states: StatesFacet, service: StatesService, store: FakeStatesStore
) -> None:
    """The effective schema is composed under the attachments lock, from what is attached by then."""
    await states.put_declaration(_decl(_OLD))
    await service.put_template(_template_doc("box"), replace=False)
    async with store.attachments_lock():
        redeclared = asyncio.create_task(states.put_declaration(_decl({**_OLD, "extra": {"type": "string"}})))
        # Long enough for a re-declare that did not wait for the lock to finish.
        await asyncio.sleep(0.05)
        attached = {"type": "object", "properties": {**_OLD, "box": {"type": "object"}}, "additionalProperties": False}
        await guarded(
            store,
            store.upsert_attachment,
            "notes",
            "box",
            ["box"],
            {},
            {},
            template_id="box",
            effective_schema=attached,
        )
    await redeclared
    assert set(store.declarations["notes"]["effective_schema"]["properties"]) == {"text", "rank", "extra", "box"}


async def test_a_detach_keeps_the_base_schema_of_a_re_declare_saved_while_it_waits(
    states: StatesFacet, service: StatesService, store: FakeStatesStore
) -> None:
    await states.put_declaration(_decl(_OLD))
    await service.put_template(_template_doc("box"), replace=False)
    await states.attach("notes", "box", AttachBody(path=["box"]))
    wider = {**_OLD, "extra": {"type": "string"}}
    async with store.attachments_lock():
        detached = asyncio.create_task(states.detach("notes", "box"))
        await asyncio.sleep(0.05)
        store.declarations["notes"]["schema"] = _decl(wider).schema_
    await detached
    assert set(store.declarations["notes"]["effective_schema"]["properties"]) == set(wider)
