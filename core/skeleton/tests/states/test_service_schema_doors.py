"""The attach, detach, template-replace and declarations-update doors over a state with records, on an in-memory store.

The re-declare door is in ``test_service_migration.py``; the store's own transaction runs on a real Postgres in
``test_service_migration_integration.py``.
"""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states.errors import (
    DeclarationInUseError,
    MigrationFailedError,
    MigrationProgramError,
    SchemaNarrowsError,
)
from tai42_contract.states.migration import StateMigration
from tai42_contract.states.models import AttachBody, StateDeclaration, StateTemplateDocument, WriteOrigin
from tai42_contract.states.pending import HeldPendingSave
from tai42_contract.template import TemplatedText
from tai42_kit.states.schema_change_rules import SchemaChange

from tai42_skeleton.states.outbox.models import HeldRecord
from tai42_skeleton.states.service.schema_change import change_decision
from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.states.store.held_saves import HeldUnderLock

from .._fakes.states_gate import set_states_service_gate
from . import fake_service_store
from .fake_service_store import FakeStatesStore, _FakeApp, _subject, _template_doc

pytestmark = pytest.mark.usefixtures("door_context")


@pytest.fixture
def store() -> FakeStatesStore:
    return FakeStatesStore()


@pytest.fixture
def service(
    monkeypatch: pytest.MonkeyPatch, store: FakeStatesStore, check_resources_held: None
) -> Iterator[StatesService]:
    set_states_service_gate(monkeypatch, configured=True)
    with tai42_app.bound(_FakeApp()):
        yield StatesService(store=store)


def _decl(name: str) -> StateDeclaration:
    schema = {"type": "object", "properties": {"text": {"type": "string"}}, "additionalProperties": False}
    return StateDeclaration(name=name, schema=schema, subject_kinds=["thread"], default_subject_kind="thread")


def _ranked(field: str = "rank", **over: Any) -> StateTemplateDocument:
    """A template whose fragment requires ``field`` at its root."""
    schema = {"type": "object", "properties": {field: {"type": "integer"}}, "required": [field]}
    return _template_doc("ranked", schema=schema, **over)


def _snapshot(store: FakeStatesStore) -> dict[str, Any]:
    """Everything a refused change leaves as it was."""
    return copy.deepcopy(
        {
            "declarations": store.declarations,
            "attachments": store.attachments,
            "templates": store.templates,
            "records": store.records,
            "migrations": store.migrations,
            "ledger": len(store.applied_origins),
        }
    )


async def _state_with_record(service: StatesService, name: str, text: str = "one") -> int:
    """Declare ``name`` with one record; the declaration's version."""
    saved = await service.put_declaration(_decl(name))
    await service.replace(name, _subject(), {"text": text}, origin=WriteOrigin())
    return saved.version


async def _document(service: StatesService, name: str) -> dict[str, Any]:
    record = await service.read(name, _subject())
    assert record is not None
    return record.data


# --------------------------------------------------------------------------- #
# attach                                                                       #
# --------------------------------------------------------------------------- #
async def test_an_attach_that_requires_a_field_is_refused_over_records_and_accepted_with_a_migration(
    service: StatesService, store: FakeStatesStore
) -> None:
    version = await _state_with_record(service, "notes")
    await service.put_template(_ranked(), replace=False)
    before = _snapshot(store)
    body = AttachBody(path=[])

    with pytest.raises(SchemaNarrowsError, match="attach of template 'ranked' narrows its schema") as checked:
        await service.check_attach("notes", "ranked", body)
    with pytest.raises(SchemaNarrowsError, match="attach of template 'ranked' narrows its schema") as refused:
        await service.attach("notes", "ranked", body)
    assert refused.value.extra is not None
    assert refused.value.extra == checked.value.extra
    assert refused.value.extra["reasons"]
    assert (refused.value.extra["state"], refused.value.extra["template"], refused.value.extra["path"]) == (
        "notes",
        "ranked",
        [],
    )
    assert _snapshot(store) == before

    migration = StateMigration(program='. + {rank: ($subject.key | ltrimstr("t") | tonumber)}')
    migrating = body.model_copy(update={"migration": migration})
    await service.check_attach("notes", "ranked", migrating)
    saved = await service.attach("notes", "ranked", migrating, origin=WriteOrigin(consumer="editor"))

    assert (saved.migrated, saved.held) == (1, [])
    assert saved.version > version
    assert await _document(service, "notes") == {"text": "one", "rank": 1}
    (entry,) = await service.list_migrations("notes")
    assert (entry.template, entry.path, entry.records) == ("ranked", [], 1)
    assert (entry.from_version, entry.to_version) == (version, saved.version)
    assert store.applied_origins[-1].consumer == "editor"


async def test_an_attach_without_records_or_with_optional_fields_needs_no_migration(service: StatesService) -> None:
    await service.put_template(_ranked(), replace=False)
    await service.put_template(_template_doc("plain"), replace=False)
    await service.put_declaration(_decl("empty"))
    assert (await service.attach("empty", "ranked", AttachBody(path=[]))).migrated is None
    await _state_with_record(service, "notes")
    assert (await service.attach("notes", "plain", AttachBody(path=["box"]))).migrated is None
    assert await _document(service, "notes") == {"text": "one"}
    assert await service.list_migrations("notes") == []


@pytest.mark.parametrize("call", ["attach", "check_attach"])
async def test_an_attach_whose_program_does_not_compile_changes_nothing(
    service: StatesService, store: FakeStatesStore, call: str
) -> None:
    await _state_with_record(service, "notes")
    await service.put_template(_ranked(), replace=False)
    before = _snapshot(store)
    with pytest.raises(MigrationProgramError, match="does not compile"):
        await getattr(service, call)(
            "notes", "ranked", AttachBody(path=[], migration=StateMigration(program="{rank: "))
        )
    assert _snapshot(store) == before


async def test_a_failed_attach_migration_names_the_attachment_and_changes_nothing(
    service: StatesService, store: FakeStatesStore
) -> None:
    await _state_with_record(service, "notes")
    await service.put_template(_ranked(), replace=False)
    before = _snapshot(store)
    with pytest.raises(MigrationFailedError) as failed:
        await service.attach("notes", "ranked", AttachBody(path=[], migration=StateMigration(program=".")))
    assert failed.value.extra is not None
    assert {key: failed.value.extra[key] for key in ("state", "template", "path")} == {
        "state": "notes",
        "template": "ranked",
        "path": [],
    }
    assert _snapshot(store) == before


# --------------------------------------------------------------------------- #
# detach                                                                       #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("program", "document"),
    [
        pytest.param("del(.box)", {"text": "one"}, id="dropped"),
        pytest.param('{text: "\\(.text) \\(.box.y)"}', {"text": "one 7"}, id="moved"),
    ],
)
async def test_a_detach_over_records_takes_a_migration_that_drops_or_moves_the_data(
    service: StatesService, store: FakeStatesStore, program: str, document: dict[str, Any]
) -> None:
    await _state_with_record(service, "notes")
    await service.put_template(_template_doc("plain"), replace=False)
    await service.attach("notes", "plain", AttachBody(path=["box"]))
    await service.replace("notes", _subject(), {"text": "one", "box": {"y": 7}}, origin=WriteOrigin())
    before = _snapshot(store)

    with pytest.raises(SchemaNarrowsError, match="detach of template 'plain' narrows its schema") as refused:
        await service.detach("notes", "plain")
    assert refused.value.extra is not None
    assert (refused.value.extra["template"], refused.value.extra["path"]) == ("plain", ["box"])
    assert _snapshot(store) == before

    saved = await service.detach("notes", "plain", migration=StateMigration(program=program))
    assert saved.migrated == 1
    assert await _document(service, "notes") == document
    assert await service.list_attachments("notes") == []
    (entry,) = await service.list_migrations("notes")
    assert (entry.template, entry.path, entry.to_version) == ("plain", ["box"], saved.version)


# --------------------------------------------------------------------------- #
# template replace                                                             #
# --------------------------------------------------------------------------- #
_SCORED: dict[str, Any] = {
    "parameters": {"top": {"schema": {"type": "integer"}, "default": 10}},
    "template_jq": {"half": {"jq": {"content": ".score / 2"}, "purpose": "input"}},
}


async def _attached_to_two(service: StatesService) -> None:
    """``ranked`` at ``box`` of ``events`` and, with its own parameter, of ``notes``; one ranked record in each."""
    await service.put_template(_ranked(parameters=_SCORED["parameters"]), replace=False)
    for name, text, parameters, rank in (("events", "one", {}, 3), ("notes", "two", {"top": 100}, 4)):
        await service.put_declaration(_decl(name))
        await service.attach(name, "ranked", AttachBody(path=["box"], parameters=parameters))
        await service.replace(name, _subject(), {"text": text, "box": {"rank": rank}}, origin=WriteOrigin())


async def test_a_template_replace_migrates_every_attached_state_through_its_own_subtree(
    service: StatesService, store: FakeStatesStore
) -> None:
    await _attached_to_two(service)
    before = _snapshot(store)
    with pytest.raises(SchemaNarrowsError, match="replace of template 'ranked' narrows its schema") as refused:
        await service.put_template(_ranked("score", **_SCORED), replace=True)
    assert refused.value.extra is not None
    assert (refused.value.extra["state"], refused.value.extra["path"]) == ("events", ["box"])
    assert _snapshot(store) == before

    saved = await service.put_template(
        _ranked("score", **_SCORED),
        replace=True,
        migration=StateMigration(program="{score: (.rank * $parameters.top)}"),
    )

    assert saved.migrated == 2
    assert saved.version == store.templates["ranked"]["version"]
    assert await _document(service, "events") == {"text": "one", "box": {"score": 30}}
    assert await _document(service, "notes") == {"text": "two", "box": {"score": 400}}
    for name in ("events", "notes"):
        (entry,) = await service.list_migrations(name)
        assert (entry.template, entry.path, entry.records) == ("ranked", ["box"], 1)
        assert entry.to_version == store.declarations[name]["version"]


def _closed(traced: bool) -> StateTemplateDocument:
    schema = {"type": "object", "properties": {"y": {"type": "integer"}}, "additionalProperties": False}
    return _template_doc("closed", schema=schema, trace={"enabled": traced})


async def test_a_template_replace_that_turns_tracing_off_is_refused_for_the_first_stamped_record(
    service: StatesService, store: FakeStatesStore
) -> None:
    await service.put_declaration(_decl("events"))
    await service.put_template(_closed(True), replace=False)
    await service.attach("events", "closed", AttachBody(path=["box"]))
    ops = [{"op": "set", "path": ["box"], "value": {"y": 1}}]
    await service.apply("events", _subject(), ops, op_id=None, origin=WriteOrigin())
    assert "_trace" in (await _document(service, "events"))["box"]
    before = _snapshot(store)

    with pytest.raises(SchemaNarrowsError, match=r"has a record the schema .* refuses \(.*'_trace' was unexpected"):
        await service.put_template(_closed(False), replace=True)

    assert _snapshot(store) == before


async def test_a_template_replace_that_turns_tracing_off_is_accepted_where_no_record_holds_a_stamp(
    service: StatesService, store: FakeStatesStore
) -> None:
    await service.put_declaration(_decl("events"))
    await service.put_template(_closed(True), replace=False)
    await service.attach("events", "closed", AttachBody(path=["box"]))
    await service.replace("events", _subject(), {"text": "one", "box": {"y": 1}}, origin=WriteOrigin())

    await service.put_template(_closed(False), replace=True)

    assert store.templates["closed"]["body"]["trace"]["enabled"] is False


async def test_a_template_migration_calls_the_new_documents_input_programs(service: StatesService) -> None:
    await _attached_to_two(service)
    await service.put_template(
        _ranked("score", **_SCORED),
        replace=True,
        migration=StateMigration(program="{score: (.rank * 2)} | {score: (tjq_half({}) * 4)}"),
    )
    assert await _document(service, "events") == {"text": "one", "box": {"score": 12}}


async def test_a_template_migration_reads_each_attachments_declarations(service: StatesService) -> None:
    declared = {"declarations": {"schema": {"type": "object"}}, "parameters": _SCORED["parameters"]}
    await service.put_template(_ranked(**declared), replace=False)
    for name, factor in (("events", 2), ("notes", 5)):
        await service.put_declaration(_decl(name))
        await service.attach(name, "ranked", AttachBody(path=["box"], declarations={"factor": factor}))
        await service.replace(name, _subject(), {"text": name, "box": {"rank": 3}}, origin=WriteOrigin())
    scaled = {"scaled": {"jq": {"content": ".rank * $declarations.factor"}, "purpose": "input"}}
    await service.put_template(
        _ranked("score", **declared, template_jq=scaled),
        replace=True,
        migration=StateMigration(program="{score: (tjq_scaled({}) + $declarations.factor)}"),
    )
    assert await _document(service, "events") == {"text": "events", "box": {"score": 8}}
    assert await _document(service, "notes") == {"text": "notes", "box": {"score": 20}}


async def test_a_template_migration_that_fails_on_the_second_state_rolls_back_the_first(
    service: StatesService, store: FakeStatesStore
) -> None:
    await _attached_to_two(service)
    before = _snapshot(store)
    program = 'if .rank == 4 then error("stop") else {score: .rank} end'
    with pytest.raises(MigrationFailedError, match="state 'notes' failed") as failed:
        await service.put_template(_ranked("score", **_SCORED), replace=True, migration=StateMigration(program=program))
    assert failed.value.extra is not None
    assert (failed.value.extra["state"], failed.value.extra["template"]) == ("notes", "ranked")
    assert _snapshot(store) == before


async def test_a_template_migration_leaves_a_record_without_the_subtree_without_it(service: StatesService) -> None:
    await service.put_template(_template_doc("plain"), replace=False)
    await _state_with_record(service, "notes")
    await service.attach("notes", "plain", AttachBody(path=["box"]))
    new = _template_doc("plain", schema={"type": "object", "properties": {"z": {"type": "integer"}}})
    saved = await service.put_template(new, replace=True, migration=StateMigration(program='with_entries(.key = "z")'))
    assert saved.migrated == 1
    assert await _document(service, "notes") == {"text": "one"}


async def test_a_migration_of_an_unattached_template_moves_nothing_and_is_still_compiled(
    service: StatesService, store: FakeStatesStore
) -> None:
    await service.put_template(_template_doc("plain"), replace=False)
    with pytest.raises(MigrationProgramError, match="template 'plain' does not compile"):
        await service.put_template(_template_doc("plain"), replace=True, migration=StateMigration(program="{y: "))
    saved = await service.put_template(_template_doc("plain"), replace=True, migration=StateMigration(program="."))
    assert saved.migrated == 0
    assert store.migrations == {} or not any(store.migrations.values())


# --------------------------------------------------------------------------- #
# attachment declarations                                                      #
# --------------------------------------------------------------------------- #
async def test_a_declarations_update_over_records_is_accepted_and_moves_the_version(
    service: StatesService, store: FakeStatesStore
) -> None:
    await _state_with_record(service, "notes")
    declared = {"type": "object", "properties": {"level": {"type": "integer"}}}
    await service.put_template(_template_doc("plain", declarations={"schema": declared}), replace=False)
    await service.attach("notes", "plain", AttachBody(path=["box"]))
    row = copy.deepcopy(store.declarations["notes"])

    assert await service.update_attachment_declarations("notes", "plain", {"level": 2}) == []

    assert store.declarations["notes"]["version"] > row["version"]
    assert store.declarations["notes"]["effective_schema"] == row["effective_schema"]
    assert (await service.list_attachments("notes"))[0]["declarations"] == {"level": 2}
    assert await service.list_migrations("notes") == []


async def test_a_declarations_update_refused_over_records_offers_no_migration(
    service: StatesService, store: FakeStatesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema = {"type": "object", "properties": {"text": {"type": "string"}}}
    monkeypatch.setitem(fake_service_store._CHECK_RESOURCES, "notes-schema", json.dumps(schema))
    await service.put_declaration(
        StateDeclaration(
            name="notes",
            schema=TemplatedText(id="notes-schema"),
            subject_kinds=["thread"],
            default_subject_kind="thread",
        )
    )
    await service.replace("notes", _subject(), {"text": "one"}, origin=WriteOrigin())
    await service.put_template(_template_doc("plain"), replace=False)
    await service.attach("notes", "plain", AttachBody(path=["box"]))
    narrowed = {**schema, "required": ["text", "rank"]}
    monkeypatch.setitem(fake_service_store._CHECK_RESOURCES, "notes-schema", json.dumps(narrowed))
    before = _snapshot(store)

    with pytest.raises(SchemaNarrowsError, match="declarations update of template 'plain' narrows") as refused:
        await service.update_attachment_declarations("notes", "plain", {})

    assert str(refused.value).endswith(" — erase the records first")
    assert _snapshot(store) == before


def _amount(**over: Any) -> StateDeclaration:
    schema = {"type": "object", "properties": {"amount": {"type": "number", **over}}}
    return StateDeclaration(name="notes", schema=schema, subject_kinds=["thread"], default_subject_kind="thread")


async def test_a_decimal_limit_is_judged_by_the_numbers_text_at_every_door(service: StatesService) -> None:
    await service.put_declaration(_amount(multipleOf=0.01))
    await service.replace("notes", _subject(), {"amount": 19.99}, origin=WriteOrigin())
    await service.put_declaration(_amount(multipleOf=0.01, maximum=100), migration=StateMigration(program="."))
    await service.put_declaration(_amount(multipleOf=0.01, maximum=100, description="a step"))
    with pytest.raises(MigrationFailedError, match=r"19\.995 is not a multiple of 0\.01"):
        await service.put_declaration(_amount(multipleOf=0.01), migration=StateMigration(program=".amount = 19.995"))
    assert await _document(service, "notes") == {"amount": 19.99}


async def test_a_refusal_for_held_saves_names_only_the_saves_the_schema_refuses() -> None:
    saves = [HeldPendingSave(save_id=str(i), held_by="own", subjects=[]) for i in (1, 2, 3)]
    documents = [{"n": 1}, {"n": "text"}, {"n": "other"}]
    records = [
        HeldRecord(save_id=save.save_id, held_by=save.held_by, subject=_subject(key=f"t{save.save_id}"), document=doc)
        for save, doc in zip(saves, documents, strict=True)
    ]
    change = SchemaChange(
        state="notes", effective_schema={"type": "object", "properties": {"n": {"type": "integer"}}}, act="re-declare"
    )
    decide = change_decision(change, saves, migrating=False, creates=False, check=None)

    async def no_records() -> AsyncIterator[dict[str, Any]]:
        for record in list[dict[str, Any]]():
            yield record

    with pytest.raises(DeclarationInUseError) as refused:
        await decide(
            {"effective_schema": {"type": "object"}},
            {},
            HeldUnderLock(saves=saves, records=records, uncounted=[]),
            no_records(),
        )
    assert "held pending save(s) ['2', '3'] whose document" in str(refused.value)
    assert refused.value.extra is not None
    assert [held["save_id"] for held in refused.value.extra["held"]] == ["2", "3"]
