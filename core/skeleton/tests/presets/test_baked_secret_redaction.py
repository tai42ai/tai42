"""The preset read-view secret redaction: a value baked under a secret-typed leaf of
the base tool's input schema is masked on a read, markers and non-secret leaves are
kept, and — with no schema available — every leaf fails closed.

These oracles drive the pure schema walk directly with hand-built JSON schemas (the
shape pydantic emits for ``SecretStr`` — ``{"type": "string", "format": "password",
"writeOnly": true}``), so the masking rule is pinned independently of any tool.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from tai42_contract.secrets import SECRET_PLACEHOLDER

from tai42_skeleton.presets.secret_refs import keep_masked_values, mask_all_baked_secrets, redact_baked_secrets

from .._fakes.secret_shapes import LEAF_SHAPES, nested, nested_schema

_SECRET_LEAF = {"type": "string", "format": "password", "writeOnly": True}
_MARKER = "!ENV ${VAULT_TOKEN}"


def test_masks_a_baked_secret_scalar_leaf_and_keeps_a_non_secret_one() -> None:
    schema = {"properties": {"token": _SECRET_LEAF, "label": {"type": "string"}}}
    out = redact_baked_secrets({"token": "s3kr3t", "label": "public"}, schema)
    assert out == {"token": SECRET_PLACEHOLDER, "label": "public"}


def test_keeps_an_env_marker_under_a_secret_leaf() -> None:
    # A marker is a reference the store keeps, not a baked credential — masking it
    # would hide nothing and lose the reference.
    schema = {"properties": {"token": _SECRET_LEAF}}
    assert redact_baked_secrets({"token": _MARKER}, schema) == {"token": _MARKER}


def test_masks_a_secret_branch_of_an_optional_union() -> None:
    # ``str | None`` over a ``SecretStr`` — a single secret branch is enough to mask.
    schema = {"properties": {"token": {"anyOf": [_SECRET_LEAF, {"type": "null"}]}}}
    assert redact_baked_secrets({"token": "s3kr3t"}, schema) == {"token": SECRET_PLACEHOLDER}


_PASSWORD = {"format": "password"}
_OPTIONAL_TEXT = {"anyOf": [{"type": "string"}, {"type": "null"}]}


@pytest.mark.parametrize("mark", [_PASSWORD, {"writeOnly": True}], ids=["format", "write-only"])
@pytest.mark.parametrize(
    "marked",
    [
        pytest.param(_OPTIONAL_TEXT, id="any-of"),
        pytest.param({"oneOf": [{"type": "string"}, {"type": "integer"}]}, id="one-of"),
        pytest.param({"allOf": [{"type": "string"}]}, id="all-of"),
        pytest.param({"anyOf": [True]}, id="a-choice-of-anything"),
        pytest.param({"$ref": "#/$defs/Text"}, id="reference"),
        pytest.param({"$ref": "#/$defs/Optional"}, id="reference-to-a-choice"),
        pytest.param({"$ref": "#/$defs/Gone"}, id="reference-to-nothing"),
        pytest.param({"anyOf": [{"$ref": "#/$defs/Text"}, {"type": "null"}]}, id="choice-of-a-reference"),
    ],
)
def test_masks_a_leaf_marked_beside_what_its_schema_is_split_into(marked: dict[str, Any], mark: dict[str, Any]) -> None:
    schema = {
        "properties": {
            "token": {**marked, **mark},
            "plain": marked,
            "keys": {"type": "array", "items": {**marked, **mark}},
        },
        "$defs": {"Text": {"type": "string"}, "Optional": _OPTIONAL_TEXT},
    }
    assert redact_baked_secrets({"token": "s3kr3t", "plain": "public", "keys": ["k"]}, schema) == {
        "token": SECRET_PLACEHOLDER,
        "plain": "public",
        "keys": [SECRET_PLACEHOLDER],
    }


def test_masks_a_leaf_marked_on_a_reference_another_reference_names() -> None:
    schema = {
        "properties": {"token": {"$ref": "#/$defs/Token"}},
        "$defs": {"Token": {"$ref": "#/$defs/Text", **_PASSWORD}, "Text": {"type": "string"}},
    }
    assert redact_baked_secrets({"token": "s3kr3t"}, schema) == {"token": SECRET_PLACEHOLDER}


@pytest.mark.parametrize(("schema_of", "values_of"), LEAF_SHAPES)
def test_masks_a_secret_leaf_in_every_shape_that_states_it_and_leaves_a_plain_one(
    schema_of: Callable[[dict[str, Any]], dict[str, Any]], values_of: Callable[[Any], dict[str, Any]]
) -> None:
    baked = values_of("s3kr3t")

    assert redact_baked_secrets(baked, schema_of(_SECRET_LEAF)) == values_of(SECRET_PLACEHOLDER)
    assert redact_baked_secrets(baked, schema_of({"type": "string"})) == baked


def test_masking_reads_each_step_of_a_deep_value_once() -> None:
    def asked(depth: int) -> int:
        schema, keys = nested_schema({"type": "string"})
        assert redact_baked_secrets(nested("public", depth), schema) == nested("public", depth)
        return keys.asked

    assert asked(120) - asked(80) == asked(80) - asked(40)


def test_masks_the_secrets_of_a_value_four_hundred_keys_deep() -> None:
    schema, _ = nested_schema({"type": "object", "properties": {"leaf": _SECRET_LEAF}})
    assert redact_baked_secrets(nested("s3kr3t", 400), schema) == nested(SECRET_PLACEHOLDER, 400)


@pytest.mark.parametrize(
    "members",
    [
        pytest.param([{"type": "string", "format": "uri"}, _PASSWORD], id="another-format-first"),
        pytest.param([_PASSWORD, {"type": "string", "format": "uri"}], id="another-format-last"),
        pytest.param([{"type": "string", "writeOnly": False}, {"writeOnly": True}], id="not-write-only-first"),
        pytest.param([{"writeOnly": True}, {"type": "string", "writeOnly": False}], id="not-write-only-last"),
    ],
)
def test_masks_a_leaf_any_member_of_all_of_marks(members: list[dict[str, Any]]) -> None:
    schema = {"properties": {"token": {"allOf": members}}}
    assert redact_baked_secrets({"token": "s3kr3t"}, schema) == {"token": SECRET_PLACEHOLDER}


def test_leaves_a_declared_key_the_typing_of_the_other_keys_does_not_reach() -> None:
    schema = {
        "properties": {"label": {"type": "string"}},
        "patternProperties": {"^x-": {"type": "string"}},
        "additionalProperties": _SECRET_LEAF,
    }
    assert redact_baked_secrets({"label": "a", "x-label": "b", "other": "c"}, schema) == {
        "label": "a",
        "x-label": "b",
        "other": SECRET_PLACEHOLDER,
    }


def test_masks_a_key_a_pattern_of_another_regex_dialect_may_leave_to_the_other_keys() -> None:
    schema = {"patternProperties": {r"^\p{Lu}+$": {"type": "string"}}, "additionalProperties": _SECRET_LEAF}
    assert redact_baked_secrets({"token": "s3kr3t"}, schema) == {"token": SECRET_PLACEHOLDER}


def test_masks_an_undeclared_key_the_root_types_as_a_secret() -> None:
    schema = {"properties": {"label": {"type": "string"}}, "additionalProperties": _SECRET_LEAF}
    assert redact_baked_secrets({"label": "public", "token": "s3kr3t"}, schema) == {
        "label": "public",
        "token": SECRET_PLACEHOLDER,
    }


def test_leaves_an_undeclared_key_of_an_open_root_untouched() -> None:
    schema = {"properties": {}, "additionalProperties": True}
    assert redact_baked_secrets({"label": "public"}, schema) == {"label": "public"}


def test_masks_secret_leaves_nested_in_objects_and_arrays() -> None:
    schema = {
        "properties": {
            "creds": {
                "type": "object",
                "properties": {"api_key": _SECRET_LEAF, "name": {"type": "string"}},
            },
            "keys": {"type": "array", "items": _SECRET_LEAF},
        }
    }
    baked = {"creds": {"api_key": "abc", "name": "prod"}, "keys": ["k1", "k2"]}
    out = redact_baked_secrets(baked, schema)
    assert out == {
        "creds": {"api_key": SECRET_PLACEHOLDER, "name": "prod"},
        "keys": [SECRET_PLACEHOLDER, SECRET_PLACEHOLDER],
    }


def test_leaves_everything_under_a_permissive_leaf_untouched() -> None:
    # An ``Any`` / untyped leaf carries no secret typing to key off, so a value under
    # it is not masked (the same limit the reveal walk has).
    schema = {"properties": {"blob": {}}}
    assert redact_baked_secrets({"blob": "whatever"}, schema) == {"blob": "whatever"}


def test_schema_without_properties_leaves_values_untouched() -> None:
    # A base schema carrying no ``properties`` (or a non-mapping one) types nothing, so
    # no leaf is masked.
    assert redact_baked_secrets({"a": "b"}, {}) == {"a": "b"}


def test_container_under_a_non_matching_schema_is_left_untouched() -> None:
    # A dict/list value whose schema types it as a (non-secret) scalar has no object or
    # array branch to descend, so it passes through unchanged.
    schema = {"properties": {"obj": {"type": "string"}, "arr": {"type": "string"}}}
    baked = {"obj": {"k": "v"}, "arr": ["x"]}
    assert redact_baked_secrets(baked, schema) == baked


def test_never_mutates_the_input() -> None:
    schema = {"properties": {"token": _SECRET_LEAF}}
    baked = {"token": "s3kr3t"}
    redact_baked_secrets(baked, schema)
    assert baked == {"token": "s3kr3t"}


def test_mask_all_baked_secrets_masks_every_leaf_but_keeps_markers() -> None:
    # The fail-closed fallback when the base tool's schema is unavailable: every leaf
    # is masked (a config leaf included), an ``!ENV`` marker is kept.
    baked = {"token": "s3kr3t", "label": "public", "ref": _MARKER, "nested": {"n": 1}, "list": ["a"]}
    assert mask_all_baked_secrets(baked) == {
        "token": SECRET_PLACEHOLDER,
        "label": SECRET_PLACEHOLDER,
        "ref": _MARKER,
        "nested": {"n": SECRET_PLACEHOLDER},
        "list": [SECRET_PLACEHOLDER],
    }


def test_a_mask_sent_back_stands_for_the_stored_value_at_its_place() -> None:
    stored = {"token": "s3kr3t", "creds": {"a/b": "k", "name": "prod"}, "keys": ["k1", "k2"], "none": None}
    sent = {
        "token": SECRET_PLACEHOLDER,
        "creds": {"a/b": SECRET_PLACEHOLDER, "name": "dev"},
        "keys": ["new", SECRET_PLACEHOLDER],
        "none": SECRET_PLACEHOLDER,
        "added": 1,
    }
    assert keep_masked_values(sent, stored) == {
        "token": "s3kr3t",
        "creds": {"a/b": "k", "name": "dev"},
        "keys": ["new", "k2"],
        "none": None,
        "added": 1,
    }
    assert sent["token"] == SECRET_PLACEHOLDER


@pytest.mark.parametrize(
    ("sent", "place"),
    [
        ({"added": SECRET_PLACEHOLDER}, "/added"),
        ({"creds": {"a/b": SECRET_PLACEHOLDER}}, "/creds/a~1b"),
        ({"keys": ["k1", "k2", SECRET_PLACEHOLDER]}, "/keys/2"),
        ({"token": {"nested": SECRET_PLACEHOLDER}}, "/token/nested"),
    ],
)
def test_a_mask_with_no_stored_value_at_its_place_is_refused(sent: dict[str, Any], place: str) -> None:
    with pytest.raises(ValueError, match=f"the value at {place} is the mask"):
        keep_masked_values(sent, {"token": "s3kr3t", "keys": ["k1", "k2"]})


@pytest.mark.parametrize(
    ("sent", "stored", "place"),
    [
        pytest.param(
            [{"name": "b", "key": SECRET_PLACEHOLDER}, {"name": "a", "key": SECRET_PLACEHOLDER}],
            [{"name": "a", "key": "ka"}, {"name": "b", "key": "kb"}],
            "/list/0/key",
            id="two-entries-swapped",
        ),
        pytest.param(
            [{"name": "a", "keys": [SECRET_PLACEHOLDER]}, {"name": "c", "keys": [SECRET_PLACEHOLDER]}],
            [{"name": "a", "keys": ["ka"]}, {"name": "b", "keys": ["kb"]}],
            "/list/1/keys/0",
            id="an-entry-that-reads-otherwise",
        ),
        pytest.param([_MARKER, SECRET_PLACEHOLDER], ["ka", _MARKER], "/list/1", id="a-mask-moved-past-a-reference"),
    ],
)
def test_a_mask_in_a_list_entry_that_is_not_the_stored_one_at_its_place_is_refused(
    sent: list[Any], stored: list[Any], place: str
) -> None:
    with pytest.raises(ValueError, match=f"the value at {place} is the mask"):
        keep_masked_values({"list": sent}, {"list": stored})


def test_masks_in_list_entries_left_in_place_stand_beside_an_entry_sent_whole() -> None:
    stored = {"list": [{"name": "a", "key": "ka"}, {"name": "b", "key": "kb"}, _MARKER]}
    sent = {"list": [{"name": "a", "key": SECRET_PLACEHOLDER}, {"name": "c", "key": "kc"}, _MARKER]}
    assert keep_masked_values(sent, stored) == {
        "list": [{"name": "a", "key": "ka"}, {"name": "c", "key": "kc"}, _MARKER]
    }
