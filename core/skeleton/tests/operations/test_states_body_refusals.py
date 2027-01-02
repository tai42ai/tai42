"""A states write whose body breaks its model is a 422 naming each field path and its rule, never a sent value."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

import pytest

from tai42_skeleton.operations import state_templates
from tai42_skeleton.operations import states as ops
from tai42_skeleton.operations.errors import ValidationRejectedError

_SENT = "secret-value"


def _refusal(write: Coroutine[Any, Any, Any]) -> str:
    with pytest.raises(ValidationRejectedError) as refused:
        asyncio.run(write)
    assert refused.value.status == 422
    text = str(refused.value)
    assert _SENT not in text
    return text


def test_a_record_write_on_a_malformed_subject_names_the_segment() -> None:
    assert _refusal(ops.replace_state_record("alerts", _SENT, "acme", "person", "p-1", {})) == (
        "invalid subject: target_kind: Input should be 'agent', 'tool' or 'session'"
    )


def test_a_declaration_the_model_refuses_names_each_field_path() -> None:
    declaration = {"subject_kinds": [], "default_subject_kind": "person", "retention_days": -7, "description": 7}
    assert _refusal(ops.put_state(_SENT, declaration)) == (
        "invalid declaration: description: Input should be a valid string; "
        "subject_kinds: List should have at least 1 item after validation, not 0; "
        "retention_days: Input should be greater than 0"
    )


def test_an_attach_body_the_model_refuses_names_each_field_path() -> None:
    assert _refusal(ops.attach_state_template("alerts", "notes", {"path": ["notes", 42], "parameters": _SENT})) == (
        "invalid attach body: path.1: Input should be a valid string; parameters: Input should be a valid dictionary"
    )


def test_a_fold_target_the_model_refuses_names_each_field_path() -> None:
    into = {"target_kind": "agent", "target_name": "", "kind": "person", "key": "p-2", "extra": _SENT}
    assert _refusal(ops.fold_state_record("alerts", "agent", "acme", "person", "p-1", into, "merge")) == (
        "invalid fold target: target_name: String should have at least 1 character; Extra inputs are not permitted"
    )


def test_a_template_document_the_model_refuses_names_each_field_path() -> None:
    assert _refusal(state_templates.put_state_template("notes", {"regimes": _SENT, "parameters": {"limit": 7}})) == (
        "invalid template document: "
        "parameters: Input should be a valid dictionary or instance of StateTemplateParameter; "
        "regimes: Input should be a valid list"
    )
