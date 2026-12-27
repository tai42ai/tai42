"""The rules a change of a state's effective schema meets over the schema and the records it was stored under."""

from __future__ import annotations

from typing import Any

import pytest
from jsonschema import Draft202012Validator
from tai42_contract.states.errors import SchemaNarrowsError

from tai42_kit.states.schema_change_rules import (
    AttachmentTakenBack,
    SchemaChange,
    holds_value,
    record_place,
    refuse_for_record,
)
from tai42_kit.utils.data.json_schema_util import SCHEMA_REFS

_STORED = {"type": "object", "properties": {"note": {"type": "string"}, "n": {"type": "integer"}}}


def _validator(change: SchemaChange) -> Draft202012Validator:
    return Draft202012Validator(change.effective_schema, registry=SCHEMA_REFS)


def _schema(**properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties}


def test_a_narrowing_change_is_refused_with_every_reason_and_its_place() -> None:
    change = SchemaChange(
        state="profile",
        effective_schema=_schema(n={"type": "integer"}),
        act="attach of template 'notes'",
        template="notes",
        path=["meta"],
    )
    with pytest.raises(SchemaNarrowsError) as refused:
        change.refuse_lost_fields(_STORED)
    assert str(refused.value) == (
        "state 'profile' has records and the attach of template 'notes' narrows its schema "
        "($.note: the field is removed) — give a migration that rewrites them, or erase the records first"
    )
    assert refused.value.extra == {
        "state": "profile",
        "template": "notes",
        "path": ["meta"],
        "reasons": ["$.note: the field is removed"],
    }


def test_a_widening_change_is_admitted() -> None:
    wider = _schema(note={"type": "string"}, n={"type": "number"}, extra={"type": "boolean"})
    SchemaChange(state="profile", effective_schema=wider, act="re-declare").refuse_lost_fields(_STORED)


def test_a_record_the_changed_schema_refuses_is_named() -> None:
    change = SchemaChange(state="profile", effective_schema=_schema(n={"type": "string"}), act="re-declare")
    place = record_place("agent", "a", "thread", "t1")
    with pytest.raises(SchemaNarrowsError) as refused:
        refuse_for_record(change, _validator(change), place, {"n": 5})
    assert str(refused.value).startswith("state 'profile' has a record the schema of the re-declare refuses (")
    assert "agent/a thread/t1: " in str(refused.value)
    assert str(refused.value).endswith(
        ") — give a migration that rewrites the records, or erase or correct the record first"
    )
    assert refused.value.extra is not None
    assert refused.value.extra["state"] == "profile"


def test_a_record_with_a_write_stamp_the_changed_schema_has_no_room_for_is_named() -> None:
    closed = {**_schema(n={"type": "integer"}), "additionalProperties": False}
    change = SchemaChange(state="profile", effective_schema=closed, act="replace of template 'notes'")
    with pytest.raises(SchemaNarrowsError, match=r"agent/a thread/t1: .*'_trace' was unexpected"):
        refuse_for_record(change, _validator(change), "agent/a thread/t1", {"n": 5, "_trace": {"at": "x"}})


def test_a_change_whose_door_takes_no_migration_offers_none() -> None:
    change = SchemaChange(
        state="profile", effective_schema=_schema(n={"type": "string"}), act="restore", migratable=False
    )
    with pytest.raises(SchemaNarrowsError) as narrowed:
        change.refuse_lost_fields(_STORED)
    assert str(narrowed.value).endswith(") — erase the records first")
    with pytest.raises(SchemaNarrowsError) as misfit:
        refuse_for_record(change, _validator(change), "agent/a thread/t1", {"n": 5})
    assert str(misfit.value).endswith(") — erase or correct the record first")


def test_a_record_that_fits_is_admitted() -> None:
    change = SchemaChange(state="profile", effective_schema=_schema(n={"type": "integer"}), act="re-declare")
    refuse_for_record(change, _validator(change), record_place("agent", "a", "thread", "t1"), {"n": 5})


def test_a_taken_back_attachment_admits_its_removed_fields_but_not_a_value_held_in_them() -> None:
    change = AttachmentTakenBack(
        state="profile",
        effective_schema=_schema(n={"type": "integer"}),
        act="take-back of template 'notes'",
        template="notes",
        path=["note"],
    )
    change.refuse_lost_fields(_STORED)
    refuse_for_record(change, _validator(change), "agent/a thread/t1", {"n": 1})
    with pytest.raises(SchemaNarrowsError) as refused:
        refuse_for_record(change, _validator(change), "agent/a thread/t2", {"n": 1, "note": None})
    assert str(refused.value) == (
        "state 'profile' has a record the take-back of template 'notes' would lose data of: agent/a thread/t2 "
        "holds a value at ['note'] — detach the template with a migration that says what becomes of it"
    )


@pytest.mark.parametrize(
    ("document", "path", "held"),
    [
        ({"a": {"b": None}}, ["a", "b"], True),
        ({"a": {}}, ["a", "b"], False),
        ({"a": 1}, ["a", "b"], False),
        ({}, [], True),
    ],
)
def test_holds_value_reads_the_path(document: dict[str, Any], path: list[str], held: bool) -> None:
    assert holds_value(document, path) is held
