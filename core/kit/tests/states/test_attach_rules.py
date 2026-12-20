"""The rules an attach's body holds: its path a list of object keys, each value against its parameter
schema, every no-default parameter supplied, the declarations against their schema and the
template's ``check`` program, and value schemas resolved with no schema fetched."""

from __future__ import annotations

import dataclasses
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

pytest.importorskip("jq")

import referencing.exceptions
from tai42_contract.states.errors import AttachConflictError, TemplateValidationError
from tai42_contract.states.models import StateTemplateDeclarations, StateTemplateDocument, StateTemplateParameter
from tai42_contract.template import TemplatedText

from tai42_kit.compute import ComputeWorkerLostError
from tai42_kit.states.templates import StateTemplate, attach_rules, validate_template
from tai42_kit.states.templates.attach_rules import (
    effective_parameters,
    validate_attach_declarations,
    validate_attach_declarations_schema,
    validate_attach_path,
    validate_attach_values,
    validate_effective_parameters,
)
from tai42_kit.time_testing import poll_until_blocking
from tai42_kit.utils.data import JqBudgetExceededError

from ._template_documents import template_doc

_FRAGMENT: dict[str, Any] = {"type": "object", "properties": {"count": {"$parameter": "cap"}}}


async def _inline_content(text: TemplatedText) -> str:
    assert text.content is not None
    return text.content


async def _validate(template: StateTemplate, parameters: dict[str, Any], declarations: dict[str, Any]) -> None:
    await validate_attach_values(template, parameters, declarations, _inline_content)


@pytest.fixture
def hits() -> Iterator[tuple[str, list[str]]]:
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

        def log_message(self, *_args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", asked
    server.shutdown()
    poll_until_blocking(lambda: not thread.is_alive())
    server.server_close()


def test_attach_path_refusals() -> None:
    with pytest.raises(AttachConflictError, match="must be a list"):
        validate_attach_path("not-a-list")
    with pytest.raises(AttachConflictError, match="non-empty object key"):
        validate_attach_path([""])
    with pytest.raises(AttachConflictError, match="non-empty object key"):
        validate_attach_path([123])


async def test_attach_values_parameter_branches() -> None:
    param_template = validate_template(
        {
            "kind": "state-template",
            "name": "m",
            "schema": {"type": "object", "properties": {"cap": {"$parameter": "cap"}}},
            "parameters": {"cap": {"schema": {"type": "integer"}}},
        }
    )
    with pytest.raises(TemplateValidationError, match="unknown parameter"):
        await _validate(param_template, {"nope": 1}, {})
    with pytest.raises(TemplateValidationError, match="is invalid"):
        await _validate(param_template, {"cap": "not-an-int"}, {})
    with pytest.raises(TemplateValidationError, match="must supply parameter"):
        await _validate(param_template, {}, {})


async def test_attach_values_declaration_branches() -> None:
    plain = validate_template(
        {"kind": "state-template", "name": "m", "schema": {"type": "object", "properties": {"x": {"type": "string"}}}}
    )
    with pytest.raises(TemplateValidationError, match="declares no declarations section"):
        await _validate(plain, {}, {"x": 1})

    checked = validate_template(
        {
            "kind": "state-template",
            "name": "m",
            "schema": {"type": "object", "properties": {"x": {"type": "string"}}},
            "declarations": {
                "schema": {"type": "object", "properties": {"n": {"type": "integer"}}},
                "check": {"content": ".n > 0"},
            },
        }
    )
    with pytest.raises(TemplateValidationError, match="invalid under template"):
        await _validate(checked, {}, {"n": "bad"})
    with pytest.raises(TemplateValidationError, match="rejected by template"):
        await _validate(checked, {}, {"n": -1})
    # a passing declaration set clears every gate (the happy path through the check)
    await _validate(checked, {}, {"n": 3})


async def test_a_stored_document_is_judged_as_its_validated_template_is() -> None:
    # A stored document whose fragment is a by-id text, never resolved here.
    document = StateTemplateDocument.model_validate(
        template_doc(
            schema={"id": "schemas/base"},
            parameters={"cap": {"schema": {"type": "integer"}, "default": 3}},
            declarations={
                "schema": {"type": "object", "properties": {"n": {"type": "integer"}}},
                "check": {"content": ".n <= $parameters.cap"},
            },
        )
    )
    assert effective_parameters(document, None) == {"cap": 3}
    await validate_attach_values(document, None, {"n": 3}, _inline_content)
    with pytest.raises(TemplateValidationError, match="is invalid"):
        await validate_attach_values(document, {"cap": "x"}, {"n": 3}, _inline_content)
    with pytest.raises(TemplateValidationError, match="rejected by template"):
        await validate_attach_values(document, None, {"n": 4}, _inline_content)


def test_the_declarations_schema_is_judged_without_the_check() -> None:
    template = validate_template(
        template_doc(
            declarations={
                "schema": {"type": "object", "properties": {"n": {"type": "integer"}}},
                "check": {"content": "false"},
            }
        )
    )
    validate_attach_declarations_schema(template, {"n": 1})
    with pytest.raises(TemplateValidationError, match="invalid under template"):
        validate_attach_declarations_schema(template, {"n": "bad"})


async def test_attach_values_check_string_message_and_eval_error() -> None:
    stringy = validate_template(
        {
            "kind": "state-template",
            "name": "m",
            "schema": {"type": "object", "properties": {"x": {"type": "string"}}},
            "declarations": {
                "schema": {"type": "object", "properties": {"n": {"type": "integer"}}},
                "check": {"content": 'if .n > 0 then true else "n must be positive" end'},
            },
        }
    )
    with pytest.raises(TemplateValidationError, match="n must be positive"):
        await _validate(stringy, {}, {"n": -1})

    erroring = validate_template(
        {
            "kind": "state-template",
            "name": "m",
            "schema": {"type": "object", "properties": {"x": {"type": "string"}}},
            "declarations": {
                "schema": {"type": "object", "properties": {"n": {"type": "integer"}}},
                "check": {"content": '.n | error("boom")'},
            },
        }
    )
    with pytest.raises(TemplateValidationError, match="failed to evaluate"):
        await _validate(erroring, {}, {"n": 1})


async def test_a_pool_fault_in_the_declarations_check_is_not_the_author_s_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _worker_lost(*_args: object, **_kwargs: object) -> object:
        raise ComputeWorkerLostError("the compute worker ended before it returned a result")

    checked = validate_template(
        {
            "kind": "state-template",
            "name": "m",
            "schema": {"type": "object", "properties": {"x": {"type": "string"}}},
            "declarations": {
                "schema": {"type": "object", "properties": {"n": {"type": "integer"}}},
                "check": {"content": ".n > 0"},
            },
        }
    )
    monkeypatch.setattr(attach_rules, "run_jq_first", _worker_lost)
    with pytest.raises(ComputeWorkerLostError):
        await _validate(checked, {}, {"n": 1})


async def test_a_declarations_check_past_its_budget_is_the_author_s_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _budget_exceeded(*_args: object, **_kwargs: object) -> object:
        raise JqBudgetExceededError("jq evaluation exceeded 10s (JQ_TIMEOUT_SECONDS); its worker was killed")

    checked = validate_template(
        {
            "kind": "state-template",
            "name": "m",
            "schema": {"type": "object", "properties": {"x": {"type": "string"}}},
            "declarations": {
                "schema": {"type": "object", "properties": {"n": {"type": "integer"}}},
                "check": {"content": ".n > 0"},
            },
        }
    )
    monkeypatch.setattr(attach_rules, "run_jq_first", _budget_exceeded)
    with pytest.raises(TemplateValidationError) as excinfo:
        await _validate(checked, {}, {"n": 1})
    assert str(excinfo.value) == (
        "template 'm' declarations check failed to evaluate: "
        "jq evaluation exceeded 10s (JQ_TIMEOUT_SECONDS); its worker was killed"
    )


def _unchecked_template(*, parameter: dict[str, Any] | None = None, declarations: dict[str, Any] | None = None) -> Any:
    # A template as the attach validators receive it, holding value schemas no write door saw:
    # the validators themselves must fetch nothing.
    template = validate_template(template_doc(parameters={"cap": {"schema": {}}}, schema=_FRAGMENT))
    return dataclasses.replace(
        template,
        parameters={"cap": StateTemplateParameter.model_validate({"schema": parameter or {}})},
        declarations=None
        if declarations is None
        else StateTemplateDeclarations.model_validate({"schema": declarations}),
    )


async def test_the_attach_parameter_validator_fetches_no_schema(hits: tuple[str, list[str]]) -> None:
    url, asked = hits
    template = _unchecked_template(parameter={"$ref": f"{url}/param.json"})
    with pytest.raises(referencing.exceptions.Unresolvable):
        validate_effective_parameters(template, {"cap": 1})
    assert asked == []


async def test_the_attach_declarations_validator_fetches_no_schema(hits: tuple[str, list[str]]) -> None:
    url, asked = hits
    template = _unchecked_template(declarations={"$ref": f"{url}/decl.json"})
    with pytest.raises(referencing.exceptions.Unresolvable):
        await validate_attach_declarations(template, {"n": 1}, {}, _inline_content)
    assert asked == []
