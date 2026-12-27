"""The state-template document: validation of the platform keys, the refusal of any key outside them, the
schema rules its fragment is held to, parameter substitution, regime lookup and the parse of its program bodies."""

from __future__ import annotations

import re
from typing import Any

import pytest
from pydantic import ValidationError
from tai42_contract.states.errors import TemplateValidationError
from tai42_contract.states.models import StateTemplateDocument
from tai42_contract.template import TemplatedText

from tai42_kit.states.template_refs import state_template_program_bodies
from tai42_kit.states.templates import (
    StateTemplate,
    regime_for,
    substitute_parameters,
    validate_template,
    validate_template_document,
    validate_template_fragment,
)
from tai42_kit.states.templates.parameters import iter_marker_names

from ._schema_refusals import APPLICATOR, M20, meta_schema_id_taken, not_an_index
from ._template_documents import program_template_doc, template_doc


async def test_validate_minimal_template() -> None:
    template = validate_template(template_doc())
    assert isinstance(template, StateTemplate)
    assert template.name == "demo"
    assert template.trace.enabled is False
    assert template.declarations is None
    # round-trips through to_document
    assert (validate_template(template.to_document())).name == "demo"


async def test_wrong_kind_refused() -> None:
    with pytest.raises(TemplateValidationError, match="template kind"):
        validate_template(template_doc(kind="plugin_consumer"))


async def test_bad_name_refused() -> None:
    with pytest.raises(ValidationError, match="template name"):
        validate_template(template_doc(name="Not A Name"))


@pytest.mark.parametrize("name", ["a--b", "-a", "a-", "ab-"])
async def test_template_name_slug_forbids_edge_and_double_hyphens(name: str) -> None:
    # The slug rule keeps the qualified ``tjq_<template>__<jq>`` handle unambiguous: a
    # leading/trailing/consecutive hyphen is refused.
    with pytest.raises(ValidationError, match="template name"):
        validate_template(template_doc(name=name))


async def test_template_name_accepts_a_single_internal_hyphen() -> None:
    assert (validate_template(template_doc(name="a-b"))).name == "a-b"


@pytest.mark.parametrize("key", ["loop", "bogus", "widgets", "predicates"])
async def test_unknown_key_refused_plainly(key: str) -> None:
    # Any key outside the platform set is refused, naming what a state-template document
    # holds (template_jq/reconcile are IN the set; a consumer's own key like ``loop`` is not).
    with pytest.raises(ValidationError, match=f"{key}\n  Extra inputs are not permitted"):
        validate_template(template_doc(**{key: {}}))


async def test_parameters_and_defaults() -> None:
    # The marker sits at a sub-schema position, so its default is a JSON-Schema fragment.
    doc = template_doc(
        schema={"type": "object", "properties": {"cap": {"$parameter": "cap"}}},
        parameters={"cap": {"schema": {"type": "object"}, "default": {"type": "integer"}}},
    )
    template = validate_template(doc)
    assert template.defaults() == {"cap": {"type": "integer"}}


async def test_no_default_parameter_must_appear_as_marker() -> None:
    doc = template_doc(
        schema={"type": "object", "properties": {"x": {"type": "string"}}},
        parameters={"cap": {"schema": {"type": "integer"}}},
    )
    with pytest.raises(TemplateValidationError, match=r"must appear as a \$parameter marker"):
        validate_template(doc)


async def test_schema_references_undeclared_parameter() -> None:
    doc = template_doc(schema={"type": "object", "properties": {"c": {"$parameter": "cap"}}})
    with pytest.raises(TemplateValidationError, match="undeclared parameter"):
        validate_template(doc)


async def test_regime_valid_and_invalid_path() -> None:
    ok = template_doc(
        schema={"type": "object", "properties": {"items": {"type": "array", "items": {"type": "object"}}}},
        regimes=[{"path": ["items"], "regime": "composing"}],
    )
    template = validate_template(ok)
    assert template.regimes[0].regime == "composing"
    bad = template_doc(regimes=[{"path": ["nope"], "regime": "single"}])
    with pytest.raises(TemplateValidationError, match="not a property of the fragment"):
        validate_template(bad)


async def test_regime_wildcard_needs_array() -> None:
    bad = template_doc(
        schema={"type": "object", "properties": {"x": {"type": "string"}}},
        regimes=[{"path": ["x", "*"], "regime": "composing"}],
    )
    with pytest.raises(TemplateValidationError):
        validate_template(bad)


async def test_declarations_check_by_id_is_accepted_and_round_trips() -> None:
    # Validate accepts the shape and ``to_document`` emits
    # the nested templated text verbatim.
    doc = template_doc(
        declarations={"schema": {"type": "object"}, "check": {"id": "count-check", "kwargs": {"limit": 3}}}
    )
    template = validate_template(doc)
    assert template.declarations is not None
    assert template.declarations.check == TemplatedText(id="count-check", kwargs={"limit": 3})
    assert template.to_document()["declarations"]["check"] == {"id": "count-check", "kwargs": {"limit": 3}}


async def test_trace_enabled() -> None:
    template = validate_template(template_doc(trace={"enabled": True}))
    assert template.trace.enabled is True
    assert template.to_document()["trace"] == {"enabled": True}


async def test_fragment_must_be_object_schema() -> None:
    with pytest.raises(TemplateValidationError, match="valid object schema"):
        validate_template(template_doc(schema={"type": "string"}))


def test_substitute_parameters_is_pure() -> None:
    fragment = {"a": {"$parameter": "p"}, "b": 1}
    out = substitute_parameters(fragment, {"p": {"x": 1}})
    assert out == {"a": {"x": 1}, "b": 1}
    # the input is never mutated
    assert fragment == {"a": {"$parameter": "p"}, "b": 1}
    # a marker with no value is left standing
    assert substitute_parameters({"$parameter": "q"}, {}) == {"$parameter": "q"}


async def test_a_fragment_with_no_property_is_a_valid_fragment() -> None:
    template = validate_template(template_doc(name="m", schema={"type": "object"}))
    assert template.name == "m"


async def test_an_update_writing_into_a_fragment_with_no_property_is_refused() -> None:
    with pytest.raises(TemplateValidationError, match="template_jq 'bad'"):
        validate_template(
            template_doc(
                name="m",
                schema={"type": "object"},
                template_jq={"bad": {"purpose": "update", "writes": [["k"]], "jq": {"content": "[]"}}},
            )
        )


async def test_validate_template_refuses_a_fragment_in_another_schema_dialect() -> None:
    with pytest.raises(TemplateValidationError, match="draft 2020-12 document"):
        validate_template(
            template_doc(
                name="m",
                schema={
                    "$schema": "http://json-schema.org/draft-07/schema#",
                    "type": "object",
                    "properties": {"a": {"type": "string"}},
                },
            )
        )


# --------------------------------------------------------------------------- #
# the schema rules on the fragment                                              #
# --------------------------------------------------------------------------- #


async def test_a_template_whose_pointer_is_not_an_array_index_is_refused_at_save() -> None:
    ref = "#/properties/a/anyOf/-1"
    fragment = {
        "type": "object",
        "properties": {"a": {"anyOf": [{"type": "string"}, {"type": "integer"}]}, "b": {"$ref": ref}},
    }
    refusal = (
        "template 't1' schema fragment is not a valid object schema: state schema property 'b' breaks the "
        f"JSON Schema rules: {not_an_index(ref, '-1')}"
    )
    with pytest.raises(TemplateValidationError, match=re.escape(refusal)):
        validate_template({"kind": "state-template", "name": "t1", "schema": fragment})


async def test_a_template_under_a_meta_schema_identifier_is_refused_at_save() -> None:
    fragment = {"$id": APPLICATOR, "type": "object", "properties": {"m": {"$ref": M20}}}
    refusal = f"template 't1' schema fragment is not a valid object schema: {meta_schema_id_taken(APPLICATOR)}"
    with pytest.raises(TemplateValidationError, match=re.escape(refusal)):
        validate_template({"kind": "state-template", "name": "t1", "schema": fragment})


async def test_regime_for_longest_match() -> None:
    template = validate_template(
        template_doc(
            schema={
                "type": "object",
                "properties": {"a": {"type": "object", "properties": {"b": {"type": "string"}}}},
            },
            regimes=[{"path": ["a"], "regime": "composing"}, {"path": ["a", "b"], "regime": "single"}],
        )
    )
    assert regime_for(template, ["a", "b"]) == "single"
    assert regime_for(template, ["a"]) == "composing"
    assert regime_for(template, ["z"]) == "free"


# --------------------------------------------------------------------------- #
# template_jq — input programs                                                  #
# --------------------------------------------------------------------------- #
async def test_input_programs_parse_with_params_and_description() -> None:
    template = validate_template(
        program_template_doc(
            template_jq={
                "anything_due": {
                    "purpose": "input",
                    "description": "any work due",
                    "jq": {"content": "(.ledger // []) | length > 0"},
                },
                "due_set": {
                    "purpose": "input",
                    "description": "the work due",
                    "params": ["run"],
                    "jq": {"content": "[(.ledger // [])[] | {id, run: $params.run}]"},
                },
            }
        )
    )
    assert set(template.template_jq) == {"anything_due", "due_set"}
    assert template.template_jq["due_set"].purpose == "input"
    assert template.template_jq["due_set"].params == ["run"]
    assert template.template_jq["due_set"].description == "the work due"
    assert (validate_template(template.to_document())).template_jq == template.template_jq


async def test_program_bad_name_or_param_refused() -> None:
    with pytest.raises(TemplateValidationError, match="template_jq name"):
        validate_template(program_template_doc(template_jq={"Bad-Name": {"purpose": "input", "jq": {"content": "."}}}))
    with pytest.raises(TemplateValidationError, match="params"):
        validate_template(
            program_template_doc(
                template_jq={"v": {"purpose": "input", "jq": {"content": "."}, "params": ["Bad Param"]}}
            )
        )


async def test_bad_or_missing_purpose_refused() -> None:
    with pytest.raises(ValidationError, match="purpose"):
        validate_template(program_template_doc(template_jq={"v": {"jq": {"content": "."}}}))
    with pytest.raises(ValidationError, match="purpose"):
        validate_template(program_template_doc(template_jq={"v": {"purpose": "verdict", "jq": {"content": "."}}}))


async def test_purpose_specific_keys_refused() -> None:
    # An ``input`` program may not declare ``reads``/``writes``; ``params`` is admitted on
    # BOTH purposes (an update's ``params`` names its ``$input`` keys). A key outside a
    # purpose's set is refused.
    with pytest.raises(ValidationError, match="declares no reads or writes"):
        validate_template(
            program_template_doc(
                template_jq={"v": {"purpose": "input", "writes": [["ledger"]], "jq": {"content": "."}}}
            )
        )
    with pytest.raises(ValidationError, match="reads_x\n  Extra inputs are not permitted"):
        validate_template(
            program_template_doc(template_jq={"u": {"purpose": "update", "reads_x": [["a"]], "jq": {"content": "[]"}}})
        )


async def test_update_may_declare_params_naming_its_input_keys() -> None:
    template = validate_template(
        program_template_doc(
            template_jq={
                "outcome": {
                    "purpose": "update",
                    "params": ["verdict"],
                    "writes": [["ledger"]],
                    "jq": {"content": '[{op: "set", path: ["ledger"], value: $input.verdict}]'},
                }
            }
        )
    )
    assert template.template_jq["outcome"].params == ["verdict"]
    # to_document round-trips update params.
    assert (validate_template(template.to_document())).template_jq == template.template_jq


# --------------------------------------------------------------------------- #
# template_jq — update programs                                                 #
# --------------------------------------------------------------------------- #
async def test_update_programs_parse_reads_and_writes() -> None:
    template = validate_template(
        program_template_doc(
            template_jq={
                "outcome": {
                    "purpose": "update",
                    "description": "settle",
                    "reads": [["ledger"]],
                    "writes": [["ledger"]],
                    "jq": {"content": '[{op: "set", path: ["ledger"], value: $input}]'},
                },
            }
        )
    )
    assert template.template_jq["outcome"].purpose == "update"
    assert template.template_jq["outcome"].writes == [["ledger"]]
    assert (validate_template(template.to_document())).template_jq == template.template_jq


async def test_update_writing_outside_the_fragment_is_refused() -> None:
    with pytest.raises(TemplateValidationError, match="template_jq 'bad'"):
        validate_template(
            program_template_doc(
                template_jq={"bad": {"purpose": "update", "writes": [["nonesuch"]], "jq": {"content": "[]"}}}
            )
        )


async def test_update_may_write_any_regime_including_single() -> None:
    # An update program may write a ``single``-regime path (``phases``); the runtime apply
    # enforces the single-writer rule, not validation.
    template = validate_template(
        program_template_doc(
            template_jq={
                "seed": {
                    "purpose": "update",
                    "writes": [["phases"]],
                    "jq": {"content": '[{op: "set", path: ["phases"], value: []}]'},
                }
            }
        )
    )
    assert template.template_jq["seed"].writes == [["phases"]]


# --------------------------------------------------------------------------- #
# reconcile                                                                     #
# --------------------------------------------------------------------------- #
async def test_reconcile_parses_its_programs_and_the_close_input() -> None:
    template = validate_template(
        program_template_doc(
            reconcile={
                "orphans": {"content": "[.ledger[]? | {id, label: .id}]"},
                "close": {"content": '[{op: "remove_by_key", path: ["ledger"], key_field: "id", key: $orphan.id}]'},
                "input": {"schema": {"type": "object"}, "check": {"content": ".reason != null"}},
            }
        )
    )
    assert template.reconcile is not None
    assert template.reconcile.orphans.content is not None
    assert template.reconcile.orphans.content.startswith("[.ledger")
    assert template.to_document()["reconcile"]["input"] == {
        "schema": {"type": "object"},
        "check": {"content": ".reason != null"},
    }
    assert (validate_template(template.to_document())).reconcile == template.reconcile


@pytest.mark.parametrize("extra", [{}, {"input": {"schema": {"type": "object"}}}], ids=["no-input", "schema-only"])
async def test_reconcile_emits_the_close_input_as_declared(extra: dict[str, Any]) -> None:
    reconcile = {"orphans": {"content": "[]"}, "close": {"content": "[]"}, **extra}
    template = validate_template(program_template_doc(reconcile=reconcile))
    assert template.to_document()["reconcile"] == reconcile
    assert (validate_template(template.to_document())).reconcile == template.reconcile


async def test_a_blank_reconcile_input_check_is_refused() -> None:
    with pytest.raises(TemplateValidationError) as excinfo:
        validate_template(
            program_template_doc(
                reconcile={
                    "orphans": {"content": "[]"},
                    "close": {"content": "[]"},
                    "input": {"schema": {"type": "object"}, "check": {"content": "  "}},
                }
            )
        )
    assert str(excinfo.value) == "reconcile input check must be a non-empty jq predicate or omitted"


async def test_reconcile_missing_a_program_is_refused() -> None:
    with pytest.raises(ValidationError, match=r"reconcile\.close\n  Field required"):
        validate_template(program_template_doc(reconcile={"orphans": {"content": "."}}))


async def test_empty_or_badly_named_members_are_refused() -> None:
    with pytest.raises(TemplateValidationError, match="template_jq 'v' jq must be a non-empty"):
        validate_template(program_template_doc(template_jq={"v": {"purpose": "input", "jq": {"content": "  "}}}))
    with pytest.raises(TemplateValidationError, match="template_jq name"):
        validate_template(
            program_template_doc(template_jq={"Bad-Rule": {"purpose": "update", "jq": {"content": "[]"}}})
        )
    with pytest.raises(TemplateValidationError, match="template_jq 'r' jq must be a non-empty"):
        validate_template(program_template_doc(template_jq={"r": {"purpose": "update", "jq": {"content": ""}}}))
    with pytest.raises(TemplateValidationError, match="reconcile close must be a non-empty"):
        validate_template(program_template_doc(reconcile={"orphans": {"content": "."}, "close": {"content": "  "}}))


# --------------------------------------------------------------------------- #
# by-id program bodies (a stored resource holds the jq)                         #
# --------------------------------------------------------------------------- #
async def test_template_jq_by_id_is_accepted_and_round_trips() -> None:
    # Validate accepts the shape and ``to_document`` emits
    # the nested templated text verbatim, so the by-id reference round-trips.
    doc = program_template_doc(
        template_jq={
            "any_due": {"purpose": "input", "jq": {"id": "stored-any-due", "kwargs": {"limit": 3}}},
        }
    )
    template = validate_template(doc)
    assert template.template_jq["any_due"].jq == TemplatedText(id="stored-any-due", kwargs={"limit": 3})
    assert template.to_document()["template_jq"]["any_due"]["jq"] == {"id": "stored-any-due", "kwargs": {"limit": 3}}
    assert (validate_template(template.to_document())).template_jq == template.template_jq


async def test_reconcile_by_id_is_accepted_and_round_trips() -> None:
    doc = program_template_doc(
        reconcile={
            "orphans": {"id": "stored-orphans"},
            "close": {"id": "stored-close"},
            "input": {"schema": {"type": "object"}, "check": {"id": "stored-check"}},
        }
    )
    template = validate_template(doc)
    assert template.reconcile is not None
    assert template.reconcile.orphans == TemplatedText(id="stored-orphans")
    assert template.reconcile.close == TemplatedText(id="stored-close")
    assert template.to_document()["reconcile"] == doc["reconcile"]
    assert (validate_template(template.to_document())).reconcile == template.reconcile


async def test_program_body_with_a_stray_key_is_refused() -> None:
    # A stray key inside the nested templated-text value is refused by the value type.
    with pytest.raises(ValidationError, match=r"template_jq\.v\.jq\.extra\n  Extra inputs are not permitted"):
        validate_template(
            program_template_doc(template_jq={"v": {"purpose": "input", "jq": {"content": ".", "extra": 1}}})
        )
    with pytest.raises(ValidationError, match=r"reconcile\.orphans\.extra\n  Extra inputs are not permitted"):
        validate_template(
            program_template_doc(
                reconcile={
                    "orphans": {"content": ".", "extra": 1},
                    "close": {"content": "."},
                }
            )
        )


def test_a_by_id_fragment_document_is_checked_without_its_fragment() -> None:
    typed = validate_template_document(template_doc(schema={"id": "schemas/base"}))
    assert typed.schema_ == TemplatedText(id="schemas/base")
    with pytest.raises(TemplateValidationError, match="template_jq name"):
        validate_template_document(
            template_doc(
                schema={"id": "schemas/base"}, template_jq={"Bad": {"purpose": "input", "jq": {"content": "."}}}
            )
        )


def test_a_fragment_is_checked_against_its_document_and_answered_with_the_defaults_in_place() -> None:
    typed = validate_template_document(
        template_doc(
            schema={"id": "schemas/base"},
            parameters={"cap": {"schema": {"type": "object"}, "default": {"type": "integer"}}},
            regimes=[{"path": ["cap"], "regime": "single"}],
        )
    )
    fragment = {"type": "object", "properties": {"cap": {"$parameter": "cap"}}}
    assert validate_template_fragment(typed, fragment) == {"type": "object", "properties": {"cap": {"type": "integer"}}}
    with pytest.raises(TemplateValidationError, match="not a property of the fragment"):
        validate_template_fragment(typed, {"type": "object", "properties": {"other": {"type": "string"}}})


def test_the_program_bodies_are_listed_with_their_sites_in_document_order() -> None:
    doc = program_template_doc(
        declarations={"schema": {"type": "object"}, "check": {"id": "stored-declarations"}},
        reconcile={
            "orphans": {"id": "stored-orphans"},
            "close": {"content": "[]"},
            "input": {"schema": {"type": "object"}, "check": {"id": "stored-input"}},
        },
    )
    bodies = state_template_program_bodies(StateTemplateDocument.model_validate(doc))
    assert [(site, body) for site, body in bodies if site.startswith("reconcile")] == [
        ("reconcile.orphans", TemplatedText(id="stored-orphans")),
        ("reconcile.close", TemplatedText(content="[]")),
        ("reconcile.input.check", TemplatedText(id="stored-input")),
    ]


# --------------------------------------------------------------------------- #
# paths through references and combinators                                     #
# --------------------------------------------------------------------------- #

_ITEM = {"type": "object", "properties": {"done": {"type": "boolean"}}}


@pytest.mark.parametrize(
    "items",
    [
        pytest.param({"$ref": "#/$defs/I"}, id="pointer"),
        pytest.param({"$ref": "#item"}, id="anchor"),
        pytest.param({"anyOf": [{"type": "null"}, {"$ref": "#/$defs/I"}]}, id="any-of"),
        pytest.param({"allOf": [{"properties": {"n": {}}}, {"oneOf": [{"$ref": "#/$defs/I"}]}]}, id="nested"),
    ],
)
async def test_a_path_is_followed_through_references_and_combinators(items: dict[str, Any]) -> None:
    schema = {
        "type": "object",
        "properties": {"items": {"type": "array", "items": items}},
        "$defs": {"I": {"$anchor": "item", **_ITEM}},
    }
    writes = {"tick": {"purpose": "update", "writes": [["items", "*", "done"]], "jq": {"content": "[]"}}}
    validate_template(
        template_doc(schema=schema, regimes=[{"path": ["items", "*", "done"], "regime": "single"}], template_jq=writes)
    )
    for path in (["items", "*", "late"], ["items", "*", "done", "x"]):
        with pytest.raises(TemplateValidationError, match="is not a property of the fragment"):
            validate_template(template_doc(schema=schema, regimes=[{"path": path, "regime": "single"}]))


async def test_a_path_through_a_shape_that_refers_to_itself_ends() -> None:
    schema = {
        "type": "object",
        "properties": {"tree": {"$ref": "#/$defs/N"}},
        "$defs": {
            "N": {"type": "object", "properties": {"next": {"anyOf": [{"$ref": "#/$defs/N"}, {"type": "null"}]}}}
        },
    }
    validate_template(
        template_doc(schema=schema, regimes=[{"path": ["tree", "next", "next", "next"], "regime": "single"}])
    )
    with pytest.raises(TemplateValidationError, match="'other' in"):
        validate_template(
            template_doc(schema=schema, regimes=[{"path": ["tree", "next", "other"], "regime": "single"}])
        )


# --------------------------------------------------------------------------- #
# keywords left to a required parameter                                       #
# --------------------------------------------------------------------------- #


def _open(schema: dict[str, Any], **over: Any) -> dict[str, Any]:
    """A template whose fragment is ``schema``, with every marker's parameter required and of any type."""
    return template_doc(schema=schema, parameters={name: {"schema": {}} for name in iter_marker_names(schema)}, **over)


def _marker(name: str = "p") -> dict[str, str]:
    return {"$parameter": name}


@pytest.mark.parametrize(
    "keywords",
    [
        pytest.param({"type": "string", "maxLength": _marker()}, id="limit"),
        pytest.param({"enum": _marker()}, id="choices"),
        pytest.param({"type": _marker()}, id="type"),
        pytest.param({"type": ["null", _marker()]}, id="one-type"),
        pytest.param({"type": "object", "required": ["a", _marker()]}, id="one-required-field"),
        pytest.param({"pattern": _marker(), "description": _marker("q")}, id="pattern"),
        pytest.param({"$ref": _marker()}, id="reference"),
        pytest.param({"$ref": "#/$defs/late/properties/x"}, id="reference-into-a-parameter"),
        pytest.param({"$ref": "#/x-lib/R"}, id="reference-target-under-an-unknown-keyword"),
        pytest.param({"anyOf": _marker()}, id="branches"),
        pytest.param({"properties": _marker()}, id="fields"),
        pytest.param({"allOf": [{"minimum": _marker()}]}, id="nested"),
    ],
)
async def test_any_keywords_value_may_be_left_to_a_required_parameter(keywords: dict[str, Any]) -> None:
    validate_template(
        _open(
            {
                "type": "object",
                "properties": {"a": keywords},
                "$defs": {"late": _marker("late")},
                "x-lib": {"R": {"maxLength": _marker("most")}},
            }
        )
    )


async def test_a_fault_beside_an_open_keyword_is_still_refused() -> None:
    for keywords in ({"maxLength": _marker(), "minLength": -1}, {"maxLength": _marker(), "$ref": "#/$defs/none"}):
        with pytest.raises(TemplateValidationError, match="is not a valid object schema"):
            validate_template(_open({"type": "object", "properties": {"a": keywords}}))


@pytest.mark.parametrize("keyword", ["properties", "$ref", "anyOf"])
async def test_a_path_into_a_shape_left_to_a_parameter_is_accepted(keyword: str) -> None:
    schema = {"type": "object", "properties": {"a": {keyword: _marker()}, "b": {"maxLength": _marker("n")}}}
    validate_template(_open(schema, regimes=[{"path": ["a", "k"], "regime": "single"}]))
    with pytest.raises(TemplateValidationError, match="'k' in"):
        validate_template(_open(schema, regimes=[{"path": ["b", "k"], "regime": "single"}]))
