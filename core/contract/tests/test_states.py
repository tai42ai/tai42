"""Tests for the subject-keyed state store contract.

Pins the wire-model refusals of the state store (subject charset, empty key,
declaration default-kind membership, ``extra="forbid"``), the JSON-Schema
``schema`` alias round-trip, the completed-vs-consumer origin split, the error
taxonomy, and the ``AppStates`` facet's enumerated surface.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tai42_contract import ErrorKind, error_kind
from tai42_contract.app.facets import AppStates
from tai42_contract.states import (
    PERSON_KIND,
    THREAD_KIND,
    ApplyResult,
    AttachBody,
    AttachReconcileContext,
    AttachReconcileRecords,
    CompletedOrigin,
    DeclarationInUseError,
    HeldPendingSave,
    RecordCheckItem,
    RecordCheckPage,
    RecordValidation,
    StateBatchWrite,
    StateContext,
    StateDeclaration,
    StateExistsError,
    StateNotFoundError,
    StateRecord,
    StateRegimeRule,
    StatesNotConfiguredError,
    StateSubject,
    StateTemplateDocument,
    StateTemplateReconcile,
    StateTemplateReconcileInput,
    SubjectCandidates,
    SubjectRefusedError,
    TemplateJqApplyResult,
    TemplateJqCall,
    TemplateJqResult,
    TemplateValidationError,
    ValidationReason,
    WriteEntry,
    WriteOrigin,
    WritesPage,
)
from tai42_contract.template import TemplatedText

from ._helpers import protocol_members


def _subject(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {"target_kind": "tool", "target_name": "assistant", "kind": "thread", "key": "t-1"}
    body.update(overrides)
    return body


# --------------------------------------------------------------------------- #
# StateSubject
# --------------------------------------------------------------------------- #
def test_subject_accepts_a_valid_shape_and_is_frozen():
    subject = StateSubject.model_validate(_subject())
    assert (subject.target_kind, subject.target_name, subject.kind, subject.key) == (
        "tool",
        "assistant",
        "thread",
        "t-1",
    )
    with pytest.raises(ValidationError):
        subject.key = "other"  # type: ignore[misc]


def test_subject_equality_is_all_four_fields():
    base = StateSubject.model_validate(_subject())
    assert base == StateSubject.model_validate(_subject())
    assert base != StateSubject.model_validate(_subject(key="t-2"))
    assert base != StateSubject.model_validate(_subject(kind="person"))
    assert base != StateSubject.model_validate(_subject(target_name="relay"))


@pytest.mark.parametrize("kind", ["Thread", "1thread", "-thread", "thread!", "a" * 64, ""])
def test_subject_rejects_a_kind_outside_the_charset(kind: str):
    with pytest.raises(ValidationError):
        StateSubject.model_validate(_subject(kind=kind))


def test_subject_rejects_an_empty_or_blank_key():
    with pytest.raises(ValidationError):
        StateSubject.model_validate(_subject(key=""))
    with pytest.raises(ValidationError):
        StateSubject.model_validate(_subject(key="   "))


def test_subject_strips_the_key_and_bounds_its_length():
    assert StateSubject.model_validate(_subject(key="  t-1  ")).key == "t-1"
    with pytest.raises(ValidationError):
        StateSubject.model_validate(_subject(key="k" * 513))


def test_subject_rejects_extra_keys_and_an_unknown_target_kind():
    with pytest.raises(ValidationError):
        StateSubject.model_validate(_subject(bogus=1))
    with pytest.raises(ValidationError):
        StateSubject.model_validate(_subject(target_kind="channel"))


# --------------------------------------------------------------------------- #
# StateDeclaration
# --------------------------------------------------------------------------- #
def _decl(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "name": "profile",
        "schema": {"type": "object", "properties": {"a": {"type": "string"}}},
        "subject_kinds": ["thread", "person"],
        "default_subject_kind": "thread",
    }
    body.update(overrides)
    return body


def test_declaration_round_trips_the_schema_under_the_wire_key():
    decl = StateDeclaration.model_validate(_decl())
    assert decl.schema_ == {"type": "object", "properties": {"a": {"type": "string"}}}
    dumped = decl.model_dump()
    assert "schema" in dumped
    assert "schema_" not in dumped
    assert StateDeclaration.model_validate(dumped) == decl


@pytest.mark.parametrize("name", ["Profile", "-lead", "has:colon", "café", ""])
def test_declaration_rejects_a_bad_name(name: str):
    with pytest.raises(ValidationError):
        StateDeclaration.model_validate(_decl(name=name))


def test_declaration_requires_at_least_one_unique_subject_kind():
    with pytest.raises(ValidationError):
        StateDeclaration.model_validate(_decl(subject_kinds=[]))
    with pytest.raises(ValidationError):
        StateDeclaration.model_validate(_decl(subject_kinds=["thread", "thread"], default_subject_kind="thread"))


def test_declaration_rejects_a_subject_kind_outside_the_charset():
    with pytest.raises(ValidationError):
        StateDeclaration.model_validate(_decl(subject_kinds=["Thread"], default_subject_kind="Thread"))


def test_declaration_requires_the_default_kind_to_be_declared():
    with pytest.raises(ValidationError) as excinfo:
        StateDeclaration.model_validate(_decl(default_subject_kind="agent"))
    assert "default_subject_kind" in str(excinfo.value)


def test_declaration_rejects_a_nonpositive_retention_and_extra_keys():
    with pytest.raises(ValidationError):
        StateDeclaration.model_validate(_decl(retention_days=0))
    with pytest.raises(ValidationError):
        StateDeclaration.model_validate(_decl(bogus=1))
    assert StateDeclaration.model_validate(_decl(retention_days=30)).retention_days == 30


def test_declaration_carries_the_platform_composed_effective_schema():
    served = StateDeclaration.model_validate(
        _decl(effective_schema={"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "number"}}})
    )
    assert served.effective_schema == {
        "type": "object",
        "properties": {"a": {"type": "string"}, "b": {"type": "number"}},
    }
    assert StateDeclaration.model_validate(_decl()).effective_schema is None
    assert "effective_schema" in served.model_dump()


def test_declaration_carries_the_platform_composed_regimes():
    # ``regimes`` are the absolute write-regime rules the platform composes over the
    # attachments and serves on every read; a plain declaration carries none (None), and the
    # served field round-trips the composed list.
    served = StateDeclaration.model_validate(_decl(regimes=[{"path": ["sub", "tags"], "regime": "composing"}]))
    assert served.regimes == [StateRegimeRule(path=["sub", "tags"], regime="composing")]
    assert StateDeclaration.model_validate(_decl()).regimes is None
    assert "regimes" in served.model_dump()


# --------------------------------------------------------------------------- #
# StateTemplateDocument
# --------------------------------------------------------------------------- #
def test_template_document_defaults_kind_and_round_trips_schema():
    doc = StateTemplateDocument.model_validate({"name": "planner", "schema": {"type": "object"}})
    assert doc.kind == "state-template"
    assert doc.schema_ == {"type": "object"}
    assert "schema" in doc.model_dump()


def test_template_document_refuses_any_key_outside_the_platform_set():
    # The platform template document forbids anything outside its set so a stray/typo'd key
    # fails loudly at the wire — but ``template_jq``/``reconcile`` now belong to it.
    for key in ("widgets", "anything", "predicates"):
        with pytest.raises(ValidationError):
            StateTemplateDocument.model_validate({"name": "planner", "schema": {}, key: {}})


def test_template_document_round_trips_template_jq_and_reconcile():
    # template_jq/reconcile carry their typed sub-shapes and default to None so a template
    # document without them still validates. An input program carries no reads/writes; an
    # update program carries both. Each program body is a templated text.
    bare = StateTemplateDocument.model_validate({"name": "planner", "schema": {"type": "object"}})
    assert (bare.template_jq, bare.reconcile) == (None, None)
    doc = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {
                "due_set": {
                    "purpose": "input",
                    "description": "the work due",
                    "params": ["run"],
                    "jq": {"content": "."},
                },
                "outcome": {"purpose": "update", "reads": [["l"]], "writes": [["l"]], "jq": {"content": "[]"}},
            },
            "reconcile": {
                "orphans": {"content": "."},
                "close": {"content": "[]"},
                "input": {"schema": {"type": "object"}, "check": {"content": "true"}},
            },
        }
    )
    dumped = doc.model_dump(by_alias=True)
    assert dumped["template_jq"]["due_set"]["jq"] == {"content": "."}
    # An input program's served shape carries no record-path lists.
    assert "reads" not in dumped["template_jq"]["due_set"]
    assert dumped["template_jq"]["outcome"]["writes"] == [["l"]]
    assert dumped["reconcile"]["orphans"] == {"content": "."}
    assert dumped["reconcile"]["input"] == {"schema": {"type": "object"}, "check": {"content": "true"}}
    # Re-validating the dump is stable.
    assert StateTemplateDocument.model_validate(dumped) == doc


def test_reconcile_input_is_optional_and_its_check_too():
    programs = {"orphans": {"content": "[]"}, "close": {"content": "[]"}}
    assert StateTemplateReconcile.model_validate(programs).input is None
    unchecked = StateTemplateReconcile.model_validate({**programs, "input": {"schema": {"type": "object"}}})
    assert unchecked.input == StateTemplateReconcileInput(schema={"type": "object"}, check=None)
    checked = StateTemplateReconcile.model_validate(
        {**programs, "input": {"schema": {"type": "object"}, "check": {"id": "stored-check"}}}
    )
    assert checked.input is not None
    assert checked.input.check == TemplatedText(id="stored-check")


@pytest.mark.parametrize(
    ("reconcile", "reason"),
    [
        ({"orphans": {"content": "[]"}}, r"close\n  Field required"),
        (
            {"orphans": {"content": "[]"}, "close": {"content": "[]"}, "extra": 1},
            r"extra\n  Extra inputs are not permitted",
        ),
        (
            {"orphans": {"content": "[]"}, "close": {"content": "[]"}, "input": {"check": {"content": "true"}}},
            r"input\.schema\n  Field required",
        ),
        (
            {"orphans": {"content": "[]"}, "close": {"content": "[]"}, "input": {"schema": {}, "extra": 1}},
            r"input\.extra\n  Extra inputs are not permitted",
        ),
    ],
    ids=["no-close", "stray-key", "input-without-schema", "input-stray-key"],
)
def test_reconcile_refuses_a_missing_or_stray_key(reconcile: dict[str, object], reason: str):
    with pytest.raises(ValidationError, match=reason):
        StateTemplateReconcile.model_validate(reconcile)


@pytest.mark.parametrize("name", ["Planner", "1planner", "has_underscore", "a" * 64])
def test_template_document_rejects_a_bad_name(name: str):
    with pytest.raises(ValidationError):
        StateTemplateDocument.model_validate({"name": name, "schema": {}})


# --------------------------------------------------------------------------- #
# Origins, context, and the read/apply/audit shapes
# --------------------------------------------------------------------------- #
def test_write_origin_carries_only_consumer_facts():
    origin = WriteOrigin(consumer="planner", meta={"source": "s1"}, run_id="r1", op_id="e:planner:k")
    # A consumer cannot supply door/actor/turn_id — they are absent from its model.
    with pytest.raises(ValidationError):
        WriteOrigin.model_validate({"consumer": "planner", "door": "hook"})
    assert origin.consumer == "planner"
    # ``meta`` is an opaque bag stored and echoed verbatim — the platform reads no key from it.
    assert origin.meta == {"source": "s1"}


def test_write_origin_meta_is_bounded_and_must_be_a_json_object():
    from tai42_contract.states.models import MAX_ORIGIN_META_BYTES

    # A bag past the byte bound is refused loudly, naming the limit.
    oversized = {"blob": "x" * (MAX_ORIGIN_META_BYTES + 1)}
    with pytest.raises(ValidationError, match=str(MAX_ORIGIN_META_BYTES)):
        WriteOrigin(meta=oversized)
    # A non-JSON-serializable value is refused as not a JSON object.
    with pytest.raises(ValidationError, match="JSON object"):
        WriteOrigin(meta={"bad": {1, 2}})


@pytest.mark.parametrize("letter", ["ש", "ж", "😀"])
def test_write_origin_meta_is_counted_in_the_bytes_of_its_text(letter: str):
    from tai42_contract.states.models import MAX_ORIGIN_META_BYTES

    room = MAX_ORIGIN_META_BYTES - len(b'{"note":""}')
    size = len(letter.encode())
    full = {"note": letter * (room // size) + "x" * (room % size)}

    assert WriteOrigin(meta=full).meta == full
    with pytest.raises(ValidationError, match=f"origin meta is {MAX_ORIGIN_META_BYTES + 1} bytes serialized"):
        WriteOrigin(meta={"note": full["note"] + "x"})


def test_write_origin_meta_refuses_a_number_that_is_not_finite():
    with pytest.raises(ValidationError, match="origin meta must be a JSON object"):
        WriteOrigin(meta={"ratio": float("nan")})


def test_completed_origin_adds_the_platform_stamped_fields():
    completed = CompletedOrigin(consumer="planner", door="hook", actor="k-fire", turn_id="t9", inbound_id="in-1")
    assert (completed.door, completed.actor, completed.turn_id, completed.inbound_id) == (
        "hook",
        "k-fire",
        "t9",
        "in-1",
    )
    with pytest.raises(ValidationError):
        CompletedOrigin.model_validate({"door": ""})


def test_state_context_carries_a_door_name_and_is_frozen():
    ctx = StateContext(
        door="channel:twilio",
        candidates=SubjectCandidates(target_kind="tool", target_name="assistant", by_kind={PERSON_KIND: "p-1"}),
        thread="t-1",
    )
    assert ctx.candidates is not None
    assert ctx.candidates.by_kind == {PERSON_KIND: "p-1"}
    assert ctx.thread == "t-1"
    with pytest.raises(ValidationError):
        ctx.actor = "x"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        StateContext.model_validate({"door": "", "candidates": ctx.candidates.model_dump(), "thread": None})


def test_state_context_run_names_the_outermost_dispatch_row_and_defaults_to_none():
    assert StateContext(door="mcp", candidates=None, thread=None).run is None
    assert StateContext(door="mcp", candidates=None, thread=None, run="r-1").run == "r-1"


def test_state_context_candidates_are_required_and_none_is_no_subject():
    no_subject = StateContext(door="schedule", candidates=None, thread=None)
    assert no_subject.candidates is None
    with pytest.raises(ValidationError) as caught:
        StateContext.model_validate({"door": "schedule", "thread": None})
    assert [(error["type"], error["loc"]) for error in caught.value.errors()] == [("missing", ("candidates",))]


def test_state_context_thread_is_required_and_none_is_no_thread():
    no_thread = StateContext(door="schedule", candidates=None, thread=None)
    assert no_thread.thread is None
    assert StateContext(door="channel:twilio", candidates=None, thread="t-1").thread == "t-1"
    with pytest.raises(ValidationError) as caught:
        StateContext.model_validate({"door": "schedule", "candidates": None})
    assert [(error["type"], error["loc"]) for error in caught.value.errors()] == [("missing", ("thread",))]


def test_addressed_subjects_adds_the_thread_to_the_door_candidates():
    scope = SubjectCandidates(target_kind="tool", target_name="assistant", by_kind={PERSON_KIND: "p-1"})
    ctx = StateContext(door="channel:twilio", candidates=scope, thread="t-1")
    addressed = ctx.addressed_subjects()
    assert addressed is not None
    assert (addressed.target_kind, addressed.target_name) == ("tool", "assistant")
    assert addressed.by_kind == {PERSON_KIND: "p-1", THREAD_KIND: "t-1"}


def test_addressed_subjects_of_a_thread_less_door_are_its_candidates():
    # A record door carrying a thread-kind subject the creator named holds it in ``by_kind``.
    scope = SubjectCandidates(target_kind="agent", target_name="relay", by_kind={THREAD_KIND: "t-9"})
    ctx = StateContext(door="schedule", candidates=scope, thread=None)
    assert ctx.addressed_subjects() == scope


def test_addressed_subjects_need_a_target_scope():
    assert StateContext(door="channel:twilio", candidates=None, thread="t-1").addressed_subjects() is None


def test_state_context_holding_the_thread_key_in_both_homes_is_refused():
    scope = SubjectCandidates(target_kind="tool", target_name="assistant", by_kind={THREAD_KIND: "t-1"})
    with pytest.raises(ValidationError, match="the thread is its one home"):
        StateContext(door="channel:twilio", candidates=scope, thread="t-1")


def test_record_apply_and_write_entry_shapes():
    subject = StateSubject.model_validate(_subject())
    record = StateRecord(state="profile", subject=subject, data={"a": "b"}, seq=1.0, canonical_subject=subject)
    assert record.folded_from == []
    result = ApplyResult(applied=True, data={"a": "b"}, seq=2.0)
    assert result.skipped == []
    # An input-purpose result carries any JSON value; an update-purpose result carries the
    # apply outcome — a distinct model, not ApplyResult.
    input_result = TemplateJqResult(name="due_set", value=[{"id": "a"}])
    assert (input_result.name, input_result.purpose, input_result.value) == ("due_set", "input", [{"id": "a"}])
    update_result = TemplateJqApplyResult(name="outcome", applied=True, data={"ledger": []}, seq=3.0)
    assert update_result.data == {"ledger": []}
    assert update_result.skipped == []
    with pytest.raises(ValidationError):
        TemplateJqApplyResult.model_validate({"name": "x", "applied": True, "stray": 1})
    entry = WriteEntry.model_validate(
        {
            "seq": 2.0,
            "at": "2026-09-06T00:00:00Z",
            "origin": {"door": "api:states", "actor": "admin"},
            "paths": [["a"], ["items", 0, "id"]],
        }
    )
    assert entry.paths[1] == ["items", 0, "id"]
    assert entry.origin.door == "api:states"


def test_state_batch_write_accepts_an_ops_item_and_is_frozen():
    subject = StateSubject.model_validate(_subject())
    item = StateBatchWrite(
        state="profile",
        subject=subject,
        ops=[{"op": "set", "path": ["a"], "value": 1}],
        op_id="e:planner:k",
        origin=WriteOrigin(consumer="door:tool"),
    )
    assert item.template_jq is None
    assert item.input is None
    with pytest.raises(ValidationError):
        item.op_id = "other"  # type: ignore[misc]


def test_state_batch_write_accepts_a_template_jq_item_with_input():
    subject = StateSubject.model_validate(_subject())
    item = StateBatchWrite(
        state="profile",
        subject=subject,
        template_jq="outcome",
        input={"delta": 1},
        origin=WriteOrigin(consumer="template_jq"),
    )
    assert item.ops is None
    assert (item.template_jq, item.input) == ("outcome", {"delta": 1})


def test_state_batch_write_requires_exactly_one_source():
    subject = StateSubject.model_validate(_subject())
    # Neither source set is refused.
    with pytest.raises(ValidationError, match="exactly one of 'ops' or 'template_jq'"):
        StateBatchWrite(state="profile", subject=subject, origin=WriteOrigin())
    # Both sources set is refused.
    with pytest.raises(ValidationError, match="exactly one of 'ops' or 'template_jq'"):
        StateBatchWrite(state="profile", subject=subject, ops=[], template_jq="outcome", origin=WriteOrigin())


def test_state_batch_write_refuses_input_without_template_jq():
    subject = StateSubject.model_validate(_subject())
    with pytest.raises(ValidationError, match="'input' only with 'template_jq'"):
        StateBatchWrite(
            state="profile",
            subject=subject,
            ops=[{"op": "set", "path": ["a"], "value": 1}],
            input={"x": 1},
            origin=WriteOrigin(),
        )


def test_a_batch_item_and_a_program_call_name_the_principal_use_is_asked_of():
    subject = StateSubject(target_kind="tool", target_name="relay", kind="thread", key="t1")
    write = StateBatchWrite(state="alerts", subject=subject, ops=[], origin=WriteOrigin())

    assert write.principal is None
    assert TemplateJqCall(name="open_items").principal is None
    named = StateBatchWrite(state="alerts", subject=subject, ops=[], origin=WriteOrigin(), principal="alice")
    assert StateBatchWrite.model_validate(named.model_dump(mode="json")) == named
    assert named.principal == "alice"
    assert TemplateJqCall(name="open_items", principal="alice").principal == "alice"
    with pytest.raises(ValidationError, match="principal"):
        TemplateJqCall(name="open_items", principal="")


def test_state_batch_write_forbids_extra_keys():
    subject = StateSubject.model_validate(_subject())
    with pytest.raises(ValidationError):
        StateBatchWrite.model_validate(
            {"state": "profile", "subject": subject.model_dump(), "ops": [], "stray": 1, "origin": {}}
        )


def test_writes_page_wraps_items_and_a_keyset_cursor():
    page = WritesPage(
        items=[
            WriteEntry.model_validate(
                {"seq": 1.0, "at": "2026-09-06T00:00:00Z", "origin": {"door": "api:states"}, "paths": [["a"]]}
            )
        ],
        next_cursor="42",
    )
    assert page.next_cursor == "42"
    assert page.items[0].origin.door == "api:states"
    # An exhausted page carries no cursor, and the shape forbids a typo'd key.
    assert WritesPage().next_cursor is None
    with pytest.raises(ValidationError):
        WritesPage.model_validate({"items": [], "next_cursor": None, "matches": []})


def test_declaration_served_updated_at_is_optional_and_refused_shape_stays_forbid():
    # ``updated_at`` is a served-only timestamp: absent on a client write, present on a read.
    assert StateDeclaration(name="s", subject_kinds=["thread"], default_subject_kind="thread").updated_at is None
    served = StateDeclaration(
        name="s",
        subject_kinds=["thread"],
        default_subject_kind="thread",
        updated_at="2026-09-06T00:00:00Z",  # type: ignore[arg-type]
    )
    assert served.updated_at is not None


# --------------------------------------------------------------------------- #
# Error taxonomy
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (StatesNotConfiguredError("off"), ErrorKind.UNAVAILABLE),
        (StateNotFoundError("x"), ErrorKind.NOT_FOUND),
        (StateExistsError("x"), ErrorKind.CONFLICT),
        (SubjectRefusedError("bad"), ErrorKind.BAD_INPUT),
        (DeclarationInUseError("x"), ErrorKind.CONFLICT),
        (TemplateValidationError("x"), ErrorKind.BAD_INPUT),
    ],
)
def test_errors_stamp_their_transport_neutral_kind(exc: Exception, kind: ErrorKind):
    assert error_kind(exc) is kind


# --------------------------------------------------------------------------- #
# Attach body options + reconcile context
# --------------------------------------------------------------------------- #
def test_attach_body_options_default_empty_and_round_trip():
    assert AttachBody().options == {}
    body = AttachBody(path=["a"], options={"close": {"reason": "late"}})
    assert body.options == {"close": {"reason": "late"}}


def test_attach_body_still_refuses_an_unknown_key():
    with pytest.raises(ValidationError):
        AttachBody(bogus=1)  # type: ignore[call-arg]


def test_attach_reconcile_context_is_frozen_and_defaults_options():
    class _Records:
        async def read(self, subject: StateSubject) -> StateRecord | None:  # pragma: no cover - shape only
            return None

        async def list_subjects(
            self, *, kind: str | None = None, limit: int | None = None, cursor: str | None = None
        ) -> dict[str, object]:  # pragma: no cover
            return {"subjects": [], "next_cursor": None}

        async def merge(
            self, subject: StateSubject, patch: dict[str, object], *, origin: WriteOrigin
        ) -> StateRecord:  # pragma: no cover
            raise AssertionError

        async def apply(
            self, subject: StateSubject, ops: list[dict[str, object]], *, origin: WriteOrigin
        ) -> ApplyResult:  # pragma: no cover
            raise AssertionError

    records = _Records()
    assert isinstance(records, AttachReconcileRecords)
    doc = StateTemplateDocument(name="notes", schema={"type": "object"})
    ctx = AttachReconcileContext(
        state="profile",
        template=doc,
        operation="attach",
        path=["notes"],
        parameters={"limit": 3},
        previous_declarations=None,
        new_declarations={"cap": 5},
        records=records,
    )
    assert ctx.options == {}
    assert ctx.previous_declarations is None
    assert ctx.operation == "attach"
    assert ctx.path == ["notes"]
    assert ctx.parameters == {"limit": 3}
    with pytest.raises(AttributeError):
        ctx.operation = "update_declarations"  # type: ignore[misc]


# --------------------------------------------------------------------------- #
# The record-validator models
# --------------------------------------------------------------------------- #
def test_record_validation_round_trips_and_is_frozen():
    fit = RecordValidation(fits=True)
    assert fit.fits is True
    assert fit.reasons == []
    with pytest.raises(ValidationError):
        fit.fits = False  # type: ignore[misc]
    misfit = RecordValidation(fits=False, reasons=[ValidationReason(path="$.n", message="is not of type 'integer'")])
    assert [(r.path, r.message) for r in misfit.reasons] == [("$.n", "is not of type 'integer'")]


def test_record_validation_forbids_extra_keys():
    with pytest.raises(ValidationError):
        RecordValidation.model_validate({"fits": True, "reasons": [], "unexpected": 1})


def test_record_check_page_carries_misfits_checked_cursor_and_held():
    subject = StateSubject.model_validate(_subject())
    page = RecordCheckPage(
        checked=3,
        items=[RecordCheckItem(subject=subject, updated_at=1.5, reasons=[ValidationReason(path="$", message="no")])],
        next_cursor="cursor-1",
        held=[HeldPendingSave(save_id="7", held_by="7", subjects=[subject])],
    )
    assert page.checked == 3
    assert page.items[0].subject == subject
    assert page.items[0].updated_at == 1.5
    assert page.next_cursor == "cursor-1"
    assert page.held[0].save_id == "7"


def test_record_check_page_defaults_are_empty():
    page = RecordCheckPage(checked=0)
    assert page.items == []
    assert page.next_cursor is None
    assert page.held == []


# --------------------------------------------------------------------------- #
# The facet surface
# --------------------------------------------------------------------------- #
def test_appstates_enumerates_its_members():
    members = protocol_members(AppStates)
    assert members == {
        "list_declarations",
        "get_declaration",
        "put_declaration",
        "delete_declaration",
        "stats",
        "list_templates",
        "get_template",
        "put_template",
        "delete_template",
        "get_rendered_template",
        "assert_usable",
        "assert_templates_usable",
        "rendered_attachments",
        "render_template",
        "resolve_template_jq",
        "resolve_template_jq_batch",
        "resolve_subject",
        "list_attachments",
        "check_attach",
        "functions_of_attach",
        "attach",
        "update_attachment_declarations",
        "detach",
        "take_back_attachment",
        "read",
        "replace",
        "merge",
        "apply",
        "apply_batch",
        "open_unit",
        "save_staged",
        "eval_template_jq",
        "eval_template_jq_batch",
        "apply_template_jq",
        "erase",
        "fold",
        "list_subjects",
        "search",
        "validate_record",
        "check_records",
        "writes",
        "prune_expired",
        "context",
        "register_consumer_lister",
        "consumers",
        "register_template_seed",
        "register_attach_validator",
        "register_attach_reconciler",
    }
