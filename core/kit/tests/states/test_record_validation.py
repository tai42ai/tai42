"""The record validator over a schema the kit's rules accept, and the misfit reasons of a document."""

from __future__ import annotations

import re

import pytest
from jsonschema import Draft202012Validator
from tai42_contract.states import RecordValidation
from tai42_contract.states.errors import SchemaValidationError, ValueValidationError

from tai42_kit.states.record_validation import RecordValidator, document_reasons, validate_document
from tai42_kit.states.templates import compose_effective_schema, validate_template
from tai42_kit.utils.data.json_schema_util import schema_validator

_NOT_FETCHED = "it names a schema outside this one, and no schema is fetched"

_RECORD_SCHEMA = {
    "type": "object",
    "properties": {"n": {"type": "integer"}, "tag": {"type": "string"}},
    "required": ["n", "tag"],
    "additionalProperties": False,
}

_M20 = "https://json-schema.org/draft/2020-12/schema"
_APPLICATOR = "https://json-schema.org/draft/2020-12/meta/applicator"
_CORE = "https://json-schema.org/draft/2020-12/meta/core"
_META_ANCHOR_DEFS = {"x": {"$dynamicAnchor": "meta", "$ref": "#/$defs/y"}, "y": {"type": "object"}}


@pytest.mark.parametrize(
    ("schema", "doc", "paths"),
    [
        pytest.param({"type": "object"}, {"anything": 1}, [], id="object-with-no-property"),
        pytest.param(
            {
                "type": "object",
                "properties": {"x": {"$ref": "#q"}},
                "$defs": {"d": {"$dynamicAnchor": "q", "type": "string"}},
            },
            {"x": 1},
            ["$.x"],
            id="plain-ref-to-a-dynamic-anchor",
        ),
        pytest.param(
            {"type": "object", "properties": {"a": {"$ref": "#/x/t"}}, "x": {"t": {"type": "string"}}},
            {"a": 1},
            ["$.a"],
            id="pointer-target-under-an-unknown-keyword",
        ),
        *(
            pytest.param(
                {"type": "object", "properties": {"a": {"type": "string"}}, **never},
                {"a": 1},
                ["$.a"],
                id=f"unevaluated-cycle-{name}",
            )
            for name, never in (
                ("then", {"then": {"$ref": "#"}}),
                ("else", {"else": {"$ref": "#"}}),
                ("unreached-def", {"$defs": {"x": {"$ref": "#/$defs/x"}}}),
            )
        ),
        pytest.param(
            {
                "type": "object",
                "properties": {"n": {"type": "integer"}, "kids": {"type": "array", "items": {"$ref": "#"}}},
            },
            {"kids": [{"kids": [{"n": "s"}]}]},
            ["$.kids[0].kids[0].n"],
            id="recursion-through-items",
        ),
        pytest.param(
            {
                "type": "object",
                "properties": {"n": {"type": "integer"}, "kids": {"contains": {"$ref": "#"}, "minContains": 0}},
            },
            {"kids": [{"n": 1}]},
            [],
            id="recursion-through-contains",
        ),
        pytest.param(
            {
                "type": "object",
                "properties": {"m": {"$ref": "#/$defs/s"}},
                "$defs": {"s": {"type": ["object", "string"], "maxLength": 3, "propertyNames": {"$ref": "#/$defs/s"}}},
            },
            {"m": {"long-name": 1}},
            ["$.m"],
            id="recursion-through-property-names",
        ),
        pytest.param(
            {"type": "object", "properties": {"n": {"type": "integer"}}, "unevaluatedProperties": {"$ref": "#"}},
            {"extra": {"n": "s"}},
            ["$"],  # an unevaluated-property misfit is reported on the object carrying it
            id="recursion-through-unevaluated-properties",
        ),
        pytest.param(
            {"type": "object", "properties": {"n": {"type": "integer"}, "child": {"$ref": "#"}}},
            {"child": {"child": {"n": "s"}}},
            ["$.child.child.n"],
            id="recursive-data-schema",
        ),
        pytest.param(
            # ``x`` sits under an unknown keyword: only ``b``'s anchor is registered, so ``#t`` is ``b``.
            {
                "type": "object",
                "properties": {"a": {"$ref": "#/x"}, "b": {"$anchor": "t", "type": "string"}, "c": {"$ref": "#t"}},
                "x": {"$anchor": "t", "type": "integer"},
            },
            {"c": 1},
            ["$.c"],
            id="registered-anchor",
        ),
    ],
)
def test_record_validator_reports_misfits_through_every_reference_it_follows(
    schema: dict, doc: dict, paths: list[str]
) -> None:
    assert [r.path for r in RecordValidator(schema).validate(doc).reasons] == paths


@pytest.mark.parametrize(
    ("schema", "fits", "misfits"),
    [
        pytest.param(
            {"type": "object", "properties": {"m": {"$ref": _M20}}, "$defs": _META_ANCHOR_DEFS},
            {"type": "string"},
            {"type": 1},
            id="meta-schema-beside-its-anchor-name-without-a-root-id",
        ),
        pytest.param(
            {
                "$id": "https://e.com/s",
                "type": "object",
                "properties": {"m": {"$ref": f"{_CORE}#/$defs/anchorString"}},
                "$defs": _META_ANCHOR_DEFS,
            },
            "ab",
            "1 2",
            id="meta-schema-subschema-binding-no-dynamic-name",
        ),
    ],
)
def test_record_validator_checks_a_value_against_the_meta_schema_it_references(
    schema: dict, fits: object, misfits: object
) -> None:
    validator = RecordValidator(schema)
    assert validator.validate({"m": fits}).fits
    assert not validator.validate({"m": misfits}).fits


def test_a_record_checked_against_an_accepted_schema_meets_only_validation_errors() -> None:
    schema = {
        "type": "object",
        "$defs": {"tag": {"$anchor": "tag", "type": "string"}},
        "properties": {
            "a": {"oneOf": [{"$ref": "#tag"}, {"$ref": "#/$defs/tag", "minLength": 3}]},
            "b": {"type": "object", "patternProperties": {"^x": {}}, "additionalProperties": False},
        },
    }
    validator = RecordValidator(schema)
    for doc in ({"a": "s"}, {"a": 1}, {"b": {"y": 1}}, {"a": "sss", "b": {"x": 1}}):
        assert isinstance(validator.validate(doc), RecordValidation)


def test_document_reasons_empty_when_the_document_fits() -> None:
    validator = Draft202012Validator(_RECORD_SCHEMA)
    assert document_reasons(validator, {"n": 1, "tag": "x"}) == []


def test_document_reasons_lists_every_failure_sorted_by_json_path() -> None:
    validator = Draft202012Validator(_RECORD_SCHEMA)
    # Two independent failures: the wrong type on ``n`` and an undeclared extra key. Both are
    # reported (never only the first), ordered by json_path.
    reasons = document_reasons(validator, {"n": "nope", "extra": 1})
    paths = [r.path for r in reasons]
    assert paths == sorted(paths)
    joined = " ".join(f"{r.path} {r.message}" for r in reasons)
    assert "'tag' is a required property" in joined
    assert "extra" in joined  # additionalProperties refusal
    assert any(r.path == "$.n" for r in reasons)  # the type failure names the node


def test_document_reasons_reports_a_root_non_object() -> None:
    validator = Draft202012Validator(_RECORD_SCHEMA)
    reasons = document_reasons(validator, ["not", "an", "object"])  # pyright: ignore[reportArgumentType] - the wrong shape is the input
    assert reasons
    assert all(r.path == "$" for r in reasons)


def test_record_validator_answers_fits_with_no_reasons() -> None:
    assert RecordValidator(_RECORD_SCHEMA).validate({"n": 1, "tag": "x"}) == RecordValidation(fits=True, reasons=[])


def test_record_validator_reports_every_misfit_reason_sorted_by_json_path() -> None:
    doc = {"n": "nope", "extra": 1}
    result = RecordValidator(_RECORD_SCHEMA).validate(doc)
    assert result.fits is False
    paths = [r.path for r in result.reasons]
    assert paths == sorted(paths)
    joined = " ".join(f"{r.path} {r.message}" for r in result.reasons)
    assert "'tag' is a required property" in joined
    assert "extra" in joined
    assert any(r.path == "$.n" for r in result.reasons)
    assert result.reasons == document_reasons(Draft202012Validator(_RECORD_SCHEMA), doc)


def test_record_validator_refuses_a_non_object_document() -> None:
    validator = RecordValidator(_RECORD_SCHEMA)
    with pytest.raises(ValueValidationError, match="a record document must be a JSON object"):
        validator.validate(["not", "an", "object"])


@pytest.mark.parametrize(
    ("schema", "match"),
    [
        ({"type": "string"}, '"type": "object"'),
        ({"type": "object", "properties": {"n": {"type": 123}}}, "breaks the JSON Schema rules"),
        (
            {"type": "object", "properties": {"a": {"$ref": "http://x/y"}}},
            _NOT_FETCHED,
        ),
        ({"type": "object", "properties": {"a": {"$ref": "#/$defs/missing"}}}, "does not resolve"),
        (
            {"type": "object", "properties": {"x": {"type": "string"}}, "allOf": [{"$dynamicRef": "#m"}]},
            "dynamicRef",
        ),
        pytest.param(
            {"type": "object", "properties": {"x": {"$ref": "#k"}, "y": {"const": {"$anchor": "k"}}}},
            "does not resolve",
            id="ref-to-an-anchor-only-in-data",
        ),
        pytest.param(
            {
                "type": "object",
                "properties": {"a": {"$dynamicAnchor": "t", "type": "string"}, "b": {"$dynamicAnchor": "t"}},
            },
            "is declared more than once",
            id="duplicate-dynamic-anchor",
        ),
        pytest.param(
            {"type": "object", "properties": {"a": {"$ref": "#/x/t"}}, "x": {"t": {"type": 123}}},
            "at x/t/type: 123 is not valid",
            id="pointer-target-breaking-the-rules",
        ),
        pytest.param(
            {"type": "object", "properties": {"x": {"$ref": "#/allOf/01"}}, "allOf": [{}, {}]},
            "which is not a JSON Pointer array index",
            id="pointer-segment-not-an-array-index",
        ),
        pytest.param(
            {"$schema": "http://json-schema.org/draft-07/schema#", "type": "object"},
            "draft 2020-12 document",
            id="other-dialect",
        ),
        pytest.param(
            {
                "$id": "https://e.com/s",
                "type": "object",
                "properties": {"m": {"$ref": _M20}},
                "$defs": _META_ANCHOR_DEFS,
            },
            "would re-enter the schema here",
            id="dynamic-anchor-a-meta-schema-would-re-enter",
        ),
        pytest.param(
            {"$id": _APPLICATOR, "type": "object", "properties": {"m": {"$ref": _M20}}},
            "names a JSON Schema meta-schema",
            id="root-id-naming-a-meta-schema",
        ),
        pytest.param(
            {
                "type": "object",
                "properties": {
                    "a": {"type": "object", "patternProperties": {"x": {}, "(?i)y": {}}, "additionalProperties": False}
                },
            },
            "the keys joined with '|', which additionalProperties matches every other key against, do not compile",
            id="schema-a-validator-cannot-use",
        ),
    ],
)
def test_record_validator_refuses_an_undeclarable_schema_at_construction(schema: dict, match: str) -> None:
    with pytest.raises(SchemaValidationError, match=match):
        RecordValidator(schema)


async def test_record_validator_over_a_composed_effective_schema_with_trace() -> None:
    # A neutral consumer: a base schema and a tracing template parsed by the public template
    # parser, composed at a path into the effective schema a declared state validates against.
    base = {"type": "object", "properties": {"n": {"type": "integer"}}, "additionalProperties": False}
    template = validate_template(
        {
            "kind": "state-template",
            "name": "tag-box",
            "schema": {"type": "object", "properties": {"tag": {"type": "string"}}, "additionalProperties": False},
            "trace": {"enabled": True},
        }
    )
    validator = RecordValidator(compose_effective_schema(base, [(template, ["box"], {})]))

    stamped = {
        "n": 1,
        "box": {
            "tag": "x",
            "_trace": {"meta": None, "run": None, "turn": None, "inbound": None, "at": "2026-01-01T00:00:00Z"},
        },
    }
    assert validator.validate(stamped) == RecordValidation(fits=True, reasons=[])

    result = validator.validate({"n": 1, "box": {"tag": 5}})
    assert result.fits is False
    assert [r.path for r in result.reasons] == ["$.box.tag"]


def test_a_document_too_deep_for_a_schema_that_refers_to_itself_is_a_misfit() -> None:
    schema = {"type": "object", "properties": {"next": {"anyOf": [{"$ref": "#"}, {"type": "null"}]}}}
    document: dict = {}
    for _ in range(600):
        document = {"next": document}
    validator = Draft202012Validator(schema)

    [reason] = document_reasons(validator, document)
    assert (reason.path, reason.message) == ("$", "it nests too deeply to check against the schema")
    with pytest.raises(ValueValidationError) as caught:
        validate_document(validator, document, where="s/k")
    assert str(caught.value) == (
        "s/k: record invalid under the state schema at $: it nests too deeply to check against the schema"
    )


def test_a_decimal_limit_is_judged_by_the_numbers_text() -> None:
    validator = RecordValidator({"type": "object", "properties": {"amount": {"type": "number", "multipleOf": 0.01}}})
    assert validator.validate({"amount": 19.99}).fits
    assert [(r.path, r.message) for r in validator.validate({"amount": 19.999}).reasons] == [
        ("$.amount", "19.999 is not a multiple of 0.01")
    ]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_a_number_that_is_not_finite_is_a_misfit_named_by_its_path(value: float) -> None:
    document = {"a": 1.5, "rows": [{"n": 1}, {"n": value}], "b": {"c d": value}}
    validator = schema_validator({"type": "object"})
    assert [(r.path, r.message) for r in document_reasons(validator, document)] == [
        ("$.b['c d']", f"{value} is not a finite number"),
        ("$.rows[1].n", f"{value} is not a finite number"),
    ]
    with pytest.raises(ValueValidationError, match=re.escape(f"{value} is not a finite number")) as refused:
        validate_document(validator, {"rows": [{"n": value}]}, where="s/k")
    assert str(refused.value).startswith("s/k: record invalid under the state schema at $.rows[0].n: ")
