"""A template's parameter and declarations schemas: ``validate_template`` holds each to the schema rules."""

from __future__ import annotations

import re
from typing import Any

import pytest
from tai42_contract.states.errors import TemplateValidationError

from tai42_kit.states.templates import validate_template

from ._template_documents import template_doc

# Under the reserved ``.invalid`` top-level domain, so no reference to it can be fetched.
_REMOTE = "https://schemas.invalid"


def _parameter_doc(schema: dict[str, Any]) -> dict[str, Any]:
    return template_doc(
        parameters={"cap": {"schema": schema}},
        schema={"type": "object", "properties": {"count": {"$parameter": "cap"}}},
    )


def _declarations_doc(schema: dict[str, Any]) -> dict[str, Any]:
    return template_doc(declarations={"schema": schema})


def _reconcile_input_doc(schema: dict[str, Any]) -> dict[str, Any]:
    programs = {"orphans": {"content": "[]"}, "close": {"content": "[]"}}
    return template_doc(reconcile={**programs, "input": {"schema": schema}})


@pytest.mark.parametrize(
    ("doc", "message"),
    [
        pytest.param(
            _parameter_doc({"$ref": f"{_REMOTE}/param.json"}),
            f"parameter 'cap' schema breaks the JSON Schema rules at $ref: $ref '{_REMOTE}/param.json' does not "
            "resolve: it names a schema outside this one, and no schema is fetched",
            id="parameter-remote-ref",
        ),
        pytest.param(
            _declarations_doc({"$ref": f"{_REMOTE}/decl.json"}),
            f"declarations schema breaks the JSON Schema rules at $ref: $ref '{_REMOTE}/decl.json' does not "
            "resolve: it names a schema outside this one, and no schema is fetched",
            id="declarations-remote-ref",
        ),
        pytest.param(
            _parameter_doc({"type": "object", "properties": {"n": {"$ref": "#/$defs/missing"}}}),
            "parameter 'cap' schema property 'n' breaks the JSON Schema rules: $ref '#/$defs/missing' does not resolve",
            id="parameter-unresolved-local-ref",
        ),
        pytest.param(
            _parameter_doc({"type": 5}),
            "parameter 'cap' schema breaks the JSON Schema rules at type: 5 is not valid",
            id="parameter-meta-schema-misfit",
        ),
        pytest.param(
            _declarations_doc({"minLength": -1}),
            "declarations schema breaks the JSON Schema rules at minLength: -1 is less",
            id="declarations-meta-schema-misfit",
        ),
        pytest.param(
            _reconcile_input_doc({"type": "nope"}),
            "reconcile input schema breaks the JSON Schema rules at type: 'nope' is not valid",
            id="reconcile-input-meta-schema-misfit",
        ),
        pytest.param(
            _reconcile_input_doc({"$ref": "#/$defs/missing"}),
            "reconcile input schema breaks the JSON Schema rules at $ref: $ref '#/$defs/missing' does not resolve",
            id="reconcile-input-unresolved-ref",
        ),
        pytest.param(
            _parameter_doc(
                {
                    "type": "object",
                    "properties": {
                        "a": {
                            "type": "object",
                            "patternProperties": {"x": {}, "(?i)y": {}},
                            "additionalProperties": False,
                        }
                    },
                }
            ),
            "parameter 'cap' schema property 'a' breaks the JSON Schema rules: the keys joined with '|'",
            id="parameter-uncompilable-pattern-keys",
        ),
        pytest.param(
            _declarations_doc({"type": "object", "properties": {"a": {"type": "number", "maximum": float("nan")}}}),
            "declarations schema property 'a' has a value at maximum that is not a finite number (nan)",
            id="declarations-nan-bound",
        ),
        pytest.param(
            _parameter_doc(
                {
                    "$id": "https://e.com/s",
                    "$ref": "https://e.com/s#/x",
                    "x": {"$dynamicRef": "#/$defs/d"},
                    "$defs": {"d": {}},
                }
            ),
            "parameter 'cap' schema: $dynamicRef is not supported",
            id="parameter-dynamic-ref",
        ),
        pytest.param(
            _declarations_doc(
                {"$id": "https://e.com/s", "$ref": "s#/x", "x": {"$schema": "http://json-schema.org/draft-07/schema#"}}
            ),
            "declarations schema: $schema 'http://json-schema.org/draft-07/schema#' is not supported",
            id="declarations-other-dialect",
        ),
    ],
)
def test_validate_template_refuses_a_value_schema_that_breaks_the_schema_rules(
    doc: dict[str, Any], message: str
) -> None:
    with pytest.raises(TemplateValidationError, match=re.escape(message)):
        validate_template(doc)
