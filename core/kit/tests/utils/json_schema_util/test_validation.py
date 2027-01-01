"""validation: validate_against_json_schema (jsonschema draft 2020-12) — every
keyword enforced faithfully, the meta-schema check first, and the two-path proof
that the validator enforces oneOf-XOR and 'not' the converters collapse.
"""

import json
import re
import threading
from collections.abc import Iterator
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, override

import pytest
from jsonschema import Draft4Validator, Draft7Validator, Draft202012Validator, FormatChecker
from jsonschema.protocols import Validator
from jsonschema.validators import extend

from tai42_kit.time_testing import poll_until_blocking
from tai42_kit.utils.data.json_schema_util import (
    InvalidJsonSchemaError,
    JsonSchemaValidationError,
    check_json_schema,
    schema_validator,
    validate_against_json_schema,
    validation,
)


def test_validator_match_returns_none():
    schema = {"type": "object", "properties": {"n": {"type": "integer", "minimum": 1}}, "required": ["n"]}
    assert validate_against_json_schema({"n": 5}, schema) is None


def test_validator_mismatch_raises_with_json_path_and_value():
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    with pytest.raises(JsonSchemaValidationError) as exc:
        validate_against_json_schema({"n": "not-an-int"}, schema)
    # The typed error pinpoints the offending node and the value found there.
    assert exc.value.json_path == "$.n"
    assert exc.value.offending_value == "not-an-int"
    assert "$.n" in str(exc.value)


def test_validator_constraint_violation_raises():
    # A constraint keyword the converter drops on validation (strings pass pydantic
    # only via annotated metadata) is enforced faithfully by the validator.
    schema = {"type": "string", "minLength": 3}
    validate_against_json_schema("abc", schema)  # conforms -> no raise
    with pytest.raises(JsonSchemaValidationError):
        validate_against_json_schema("ab", schema)


def test_validator_nested_json_path():
    schema = {
        "type": "object",
        "properties": {
            "items": {"type": "array", "items": {"type": "object", "properties": {"x": {"type": "integer"}}}}
        },
    }
    with pytest.raises(JsonSchemaValidationError) as exc:
        validate_against_json_schema({"items": [{"x": 1}, {"x": "bad"}]}, schema)
    assert exc.value.json_path == "$.items[1].x"


def test_validator_meta_schema_invalid_raises_its_own_error():
    # A malformed schema fails the meta-schema check up front (a distinct error
    # type) rather than silently mis-validating the instance into a false pass.
    with pytest.raises(InvalidJsonSchemaError):
        validate_against_json_schema({"anything": True}, {"type": 123})


def test_validator_meta_schema_check_precedes_instance_check():
    # Even an instance that "looks fine" cannot slip past a broken schema.
    with pytest.raises(InvalidJsonSchemaError):
        validate_against_json_schema("hello", {"minLength": "not-a-number"})


def test_two_path_proof_oneof_xor_still_fails_validator():
    # The converter drops oneOf's exactly-one meaning (Union ceiling), but the
    # validator enforces it: a value matching BOTH branches is rejected. This is
    # the load-bearing split — the two paths together are sound.
    xor = {
        "oneOf": [
            {
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "required": ["a"],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "properties": {"b": {"type": "string"}},
                "required": ["b"],
                "additionalProperties": False,
            },
        ]
    }
    validate_against_json_schema({"a": "x"}, xor)  # matches exactly one -> ok
    with pytest.raises(JsonSchemaValidationError):
        validate_against_json_schema({"a": "x", "b": "y"}, xor)  # matches both -> fails


def test_two_path_proof_not_still_fails_validator():
    # 'not' collapses to Any in the converter but is enforced by the validator.
    schema = {"not": {"type": "string"}}
    validate_against_json_schema(42, schema)  # a non-string satisfies not-string
    with pytest.raises(JsonSchemaValidationError):
        validate_against_json_schema("a string", schema)


@pytest.fixture
def schema_server():
    """A local schema server: its base URL and the paths it was asked for."""
    asked: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            body = json.dumps({"type": "integer"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", asked
    server.shutdown()
    poll_until_blocking(lambda: not thread.is_alive())
    server.server_close()


def test_validator_refuses_a_reference_outside_the_schema_and_fetches_nothing(schema_server):
    url, asked = schema_server
    schema = {"type": "object", "properties": {"a": {"$ref": f"{url}/a.json"}}}
    refusal = f"JSON schema property 'a' breaks the JSON Schema rules: $ref '{url}/a.json' does not resolve"
    with pytest.raises(InvalidJsonSchemaError, match=re.escape(refusal)):
        validate_against_json_schema({"a": 1}, schema)
    assert asked == []


def test_validator_follows_a_reference_inside_the_schema():
    schema = {"$defs": {"n": {"type": "integer"}}, "type": "object", "properties": {"a": {"$ref": "#/$defs/n"}}}
    validate_against_json_schema({"a": 1}, schema)
    with pytest.raises(JsonSchemaValidationError, match=r"value does not match schema at \$\.a"):
        validate_against_json_schema({"a": "x"}, schema)


_CYCLE = (
    "forms a cycle of references that never descends into the instance, so checking an instance that follows it "
    "would never end"
)
_META_ANCHOR = "https://json-schema.org/draft/2020-12/schema#meta"
_M20 = "https://json-schema.org/draft/2020-12/schema"
_APPLICATOR = "https://json-schema.org/draft/2020-12/meta/applicator"
_CORE = "https://json-schema.org/draft/2020-12/meta/core"
_X_TO_Y = {"x": {"$dynamicAnchor": "meta", "$ref": "#/$defs/y"}, "y": {"type": "object"}}
_ENTERED = (
    "JSON schema breaks the JSON Schema rules at $defs/x/$dynamicAnchor: $dynamicAnchor 'meta' below the root "
    "is not allowed when the schema has an $id and refers into a JSON Schema meta-schema: "
    f"{{keyword}} '{_META_ANCHOR}' names the meta-schema's $dynamicAnchor 'meta', which would re-enter the schema "
    "here and resolve its references against the meta-schema — rename the anchor"
)


def _entering(keyword: str, defs: dict) -> dict:
    # A property naming the meta-schema's own dynamic anchor, beside an anchor of that name below a
    # root ``$id``: the lookup enters the meta-schema and comes back into the schema at ``$defs/x``.
    return {"$id": "https://e.com/r", "type": "object", "properties": {"m": {keyword: _META_ANCHOR}}, "$defs": defs}


@pytest.mark.parametrize(
    ("schema", "refusal"),
    [
        (
            {"properties": {"a": {"$ref": "#/nope"}}},
            "JSON schema property 'a' breaks the JSON Schema rules: $ref '#/nope' does not resolve: nothing at '/nope'",
        ),
        (
            {"properties": {"a": {"$ref": "#/properties/b/type"}, "b": {"type": "string"}}},
            "JSON schema property 'a' breaks the JSON Schema rules: "
            "$ref '#/properties/b/type' points at a value that is not a schema",
        ),
        ({"$ref": "#"}, f"JSON schema breaks the JSON Schema rules at $ref: $ref '#' {_CYCLE}"),
        (
            {"anyOf": [{"type": "string"}, {"$ref": "#"}]},
            f"JSON schema breaks the JSON Schema rules at anyOf/1/$ref: $ref '#' {_CYCLE}",
        ),
        (
            {
                "$id": "https://e.com/r",
                "type": "object",
                "properties": {"m": {"$ref": "https://json-schema.org/draft/2020-12/schema"}},
                "$defs": {"x": {"$dynamicAnchor": "meta", "$ref": "#/$defs/y"}, "y": {"type": "object"}},
            },
            "JSON schema breaks the JSON Schema rules at $defs/x/$dynamicAnchor: $dynamicAnchor 'meta' below the root "
            "is not allowed when the schema has an $id and refers into a JSON Schema meta-schema: the meta-schema's "
            "$dynamicRef '#meta' would re-enter the schema here and resolve its references against the meta-schema "
            "— rename the anchor",
        ),
        (
            _entering("$ref", {"x": {"$dynamicAnchor": "meta", "$ref": "#/$defs/y"}, "y": {"type": "object"}}),
            _ENTERED.format(keyword="$ref"),
        ),
        (
            _entering("$dynamicRef", {"x": {"$dynamicAnchor": "meta", "$ref": "#/$defs/y"}, "y": {"type": "object"}}),
            _ENTERED.format(keyword="$dynamicRef"),
        ),
        (_entering("$ref", {"x": {"$dynamicAnchor": "meta", "type": "object"}}), _ENTERED.format(keyword="$ref")),
        (
            {
                "type": "object",
                "properties": {"a": {"anyOf": [{"type": "string"}]}, "b": {"$ref": "#/properties/a/anyOf/-1"}},
            },
            "JSON schema property 'b' breaks the JSON Schema rules: $ref '#/properties/a/anyOf/-1' indexes an array "
            "with '-1', which is not a JSON Pointer array index: write the index as a whole number like 0 or 2",
        ),
        (
            {"$id": _APPLICATOR, "type": "object", "properties": {"m": {"$ref": _M20}}},
            f"JSON schema breaks the JSON Schema rules at $id: $id '{_APPLICATOR}' names a JSON Schema meta-schema: "
            "a schema cannot take a meta-schema's identifier — give it an identifier of its own, or drop the $id",
        ),
    ],
    ids=[
        "pointer-to-nowhere",
        "not-a-schema",
        "cycle",
        "partial-cycle",
        "meta-schema-re-entry",
        "meta-anchor-ref",
        "meta-anchor-dynamic-ref",
        "meta-anchor-without-references",
        "negative-array-index",
        "meta-schema-identifier",
    ],
)
@pytest.mark.parametrize("instance", [{}, {"a": 1}, 1], ids=["reaches-no-ref", "reaches-the-ref", "scalar"])
def test_validator_refuses_every_reference_it_cannot_follow_before_any_instance(schema, refusal, instance):
    with pytest.raises(InvalidJsonSchemaError, match=re.escape(refusal)):
        validate_against_json_schema(instance, schema)
    with pytest.raises(InvalidJsonSchemaError, match=re.escape(refusal)):
        check_json_schema(schema)


def test_validator_admits_a_pointer_into_a_meta_schema_subschema_binding_no_dynamic_name():
    # The meta-schema subschema ``anchorString`` refers to nothing, so the anchor below the root stays unreached.
    schema = {"$id": "https://e.com/r", "properties": {"p": {"$ref": f"{_CORE}#/$defs/anchorString"}}, "$defs": _X_TO_Y}
    check_json_schema(schema)
    validate_against_json_schema({"p": "ab"}, schema)
    with pytest.raises(JsonSchemaValidationError):
        validate_against_json_schema({"p": 5}, schema)


_LABELLED = {
    "type": "object",
    "properties": {"label": {"type": "string", "minLength": 1}},
    "required": ["label"],
    "additionalProperties": False,
}

_SCHEMA_VALUED = {
    "type": "object",
    "properties": {"schema": {"$ref": "https://json-schema.org/draft/2020-12/schema"}},
    "required": ["schema"],
    "additionalProperties": False,
}


@pytest.mark.parametrize(
    ("schema", "instance", "message"),
    [
        (_LABELLED, {}, "value does not match schema at $: breaks the schema's 'required' rule: 'label'"),
        (
            _LABELLED,
            {"label": "ok", "x": "s3cr3t-unknown"},
            "value does not match schema at $: breaks the schema's 'additionalProperties' rule: false",
        ),
        (_LABELLED, {"label": 7}, "value does not match schema at $.label: breaks the schema's 'type' rule: 'string'"),
        (_LABELLED, {"label": ""}, "value does not match schema at $.label: breaks the schema's 'minLength' rule: 1"),
        (
            {"type": "object", "properties": {"s": {"anyOf": [{"type": "object"}, {"type": "boolean"}]}}},
            {"s": "s3cr3t-any"},
            "value does not match schema at $.s: breaks the schema's 'anyOf' rule",
        ),
        (
            {"type": "object", "properties": {"s": {"type": ["object", "boolean"]}}},
            {"s": "s3cr3t-scalar"},
            "value does not match schema at $.s: breaks the schema's 'type' rule: 'object', 'boolean'",
        ),
        (
            _SCHEMA_VALUED,
            {"schema": {"type": "s3cr3t-type"}},
            "value does not match schema at $.schema.type: breaks the schema's 'anyOf' rule",
        ),
        (
            _SCHEMA_VALUED,
            {"schema": "s3cr3t-scalar"},
            "value does not match schema at $.schema: breaks the schema's 'type' rule: 'object', 'boolean'",
        ),
        (
            {"type": "object", "properties": {"a": False}},
            {"a": "s3cr3t-closed"},
            "value does not match schema at $: refused by the schema",
        ),
        (
            {"type": "object", "properties": {"n": {"maximum": 2.5}}},
            {"n": 99},
            "value does not match schema at $.n: breaks the schema's 'maximum' rule: 2.5",
        ),
        (
            {"type": "object", "properties": {"n": {"const": None}}},
            {"n": "s3cr3t-null"},
            "value does not match schema at $.n: breaks the schema's 'const' rule: null",
        ),
    ],
)
def test_redacted_mismatch_names_the_path_and_the_rule_never_the_value(
    schema: dict[str, object], instance: object, message: str
) -> None:
    with pytest.raises(JsonSchemaValidationError) as caught:
        validate_against_json_schema(instance, schema, redact_value=True)
    assert str(caught.value) == f"{message} (the value is not shown)"
    assert caught.value.offending_value is None
    assert caught.value.json_path
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "s3cr3t" not in str(caught.value)


def test_redacted_mode_still_refuses_a_broken_schema_first() -> None:
    with pytest.raises(InvalidJsonSchemaError):
        validate_against_json_schema({"a": 1}, {"type": "s3cr3t-type"}, redact_value=True)


def test_redacted_mode_passes_a_conforming_instance() -> None:
    assert validate_against_json_schema({"label": "ok"}, _LABELLED, redact_value=True) is None


_LINKED: dict = {
    "type": "object",
    "properties": {"next": {"anyOf": [{"$ref": "#"}, {"type": "null"}]}},
}


def _linked(nodes: int) -> dict:
    value: dict = {}
    for _ in range(nodes - 1):
        value = {"next": value}
    return value


def test_a_schema_that_refers_to_itself_follows_an_everyday_depth() -> None:
    assert validate_against_json_schema(_linked(50), _LINKED) is None


@pytest.mark.parametrize("redact_value", [False, True])
def test_an_instance_the_check_cannot_follow_to_its_end_is_refused_by_name(redact_value: bool) -> None:
    with pytest.raises(JsonSchemaValidationError) as caught:
        validate_against_json_schema(_linked(600), _LINKED, redact_value=redact_value)
    assert str(caught.value) == "value nests too deeply to check against the schema"
    assert caught.value.json_path == "$"
    assert caught.value.offending_value is None


@pytest.fixture
def checked(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[object]]:
    """Every schema the rules check is asked about, from an empty validator cache."""
    seen: list[object] = []
    real = validation.check_schema_rules

    def _count(schema: object, *args: Any, **kwargs: Any) -> None:
        seen.append(schema)
        real(schema, *args, **kwargs)

    monkeypatch.setattr(validation, "check_schema_rules", _count)
    validation._compiled_from_text.cache_clear()
    try:
        yield seen
    finally:
        validation._compiled_from_text.cache_clear()


def test_a_schema_validated_again_is_not_checked_again(checked: list[object]) -> None:
    for value in ("a", "b", "c"):
        validate_against_json_schema(
            {"kept_once": value}, {"type": "object", "properties": {"kept_once": {"type": "string"}}}
        )
    assert len(checked) == 1
    with pytest.raises(JsonSchemaValidationError):
        validate_against_json_schema(
            {"kept_once": 1}, {"type": "object", "properties": {"kept_once": {"type": "string"}}}
        )
    assert len(checked) == 1


def test_a_changed_schema_is_checked_and_validated_as_it_now_is(checked: list[object]) -> None:
    schema: dict = {"type": "object", "properties": {"changed_later": {"type": "string"}}}
    validate_against_json_schema({"changed_later": "x"}, schema)
    schema["properties"]["changed_later"]["type"] = "integer"
    with pytest.raises(JsonSchemaValidationError):
        validate_against_json_schema({"changed_later": "x"}, schema)
    assert len(checked) == 2


def test_a_refused_schema_is_refused_on_every_call(checked: list[object]) -> None:
    for _ in range(2):
        with pytest.raises(InvalidJsonSchemaError):
            validate_against_json_schema({}, {"type": "not-a-type-refused-each-time"})
    assert len(checked) == 2


def test_a_schema_with_no_exact_json_text_is_checked_and_validated_on_every_call(checked: list[object]) -> None:
    schema = {"type": "object", "properties": {"decimal_bound": {"type": "number", "maximum": Decimal("1.5")}}}
    for value in (0, 1):
        validate_against_json_schema({"decimal_bound": value}, schema)
    with pytest.raises(JsonSchemaValidationError):
        validate_against_json_schema({"decimal_bound": 2}, schema)
    assert len(checked) == 3


# -- decimal limits ----------------------------------------------------------------------------


@pytest.mark.parametrize("value", [19.99, 0.07, 1.1, -4.35, 100, 1e22, 0])
def test_a_number_whose_decimal_text_fits_the_step_is_taken(value: float) -> None:
    validate_against_json_schema(value, {"multipleOf": 0.01})


@pytest.mark.parametrize("value", [19.999, 0.001, float("nan"), float("inf")])
def test_a_number_whose_decimal_text_does_not_fit_the_step_is_refused(value: float) -> None:
    with pytest.raises(JsonSchemaValidationError, match=r"is not a multiple of 0\.01"):
        validate_against_json_schema(value, {"multipleOf": 0.01})


def test_a_whole_step_judges_whole_and_fractional_numbers() -> None:
    validate_against_json_schema(10**5000, {"multipleOf": 5})
    validate_against_json_schema(15.0, {"multipleOf": 5})
    for value in (7, 7.5):
        with pytest.raises(JsonSchemaValidationError, match="is not a multiple of 5"):
            validate_against_json_schema(value, {"multipleOf": 5})


@pytest.mark.parametrize("dialect", [Draft202012Validator, Draft7Validator, Draft4Validator])
def test_the_decimal_rule_holds_in_every_schema_version(dialect: type[Validator]) -> None:
    validator = schema_validator({"properties": {"amount": {"multipleOf": 0.01}}}, dialect)
    assert validator.is_valid({"amount": 19.99})
    assert not validator.is_valid({"amount": 19.999})


@pytest.mark.parametrize(
    "dialect", ["https://json-schema.org/draft/2020-12/schema", "http://json-schema.org/draft-07/schema#"]
)
def test_the_decimal_rule_holds_in_a_subschema_that_names_its_version(dialect: str) -> None:
    schema = {"properties": {"amount": {"$schema": dialect, "allOf": [{"multipleOf": 0.01}]}}}
    validate_against_json_schema({"amount": 19.99}, schema)
    with pytest.raises(JsonSchemaValidationError):
        validate_against_json_schema({"amount": 19.999}, schema)


def test_the_decimal_rule_keeps_the_class_s_own_pick_for_a_subschema() -> None:
    picked: list[Any] = []

    picking = extend(Draft202012Validator)

    def evolve(self: Any, **changes: Any) -> Validator:
        picked.append(changes["schema"])
        return Draft202012Validator.evolve(self, **changes)

    picking.evolve = evolve
    amount = {"$schema": "http://json-schema.org/draft-07/schema#", "multipleOf": 0.01}
    validator = schema_validator({"properties": {"amount": amount}}, picking)
    assert validator.is_valid({"amount": 19.99})
    assert not validator.is_valid({"amount": 19.995})
    assert amount in picked


def test_a_format_is_judged_where_a_checker_is_given() -> None:
    schema = {"format": "ipv4"}
    assert schema_validator(schema).is_valid("x")
    assert not schema_validator(schema, format_checker=FormatChecker()).is_valid("x")
