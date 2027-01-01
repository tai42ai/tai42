"""The rules an attach's body holds: its path a list of object keys, each value against its parameter
schema, every no-default parameter supplied, the declarations against their schema and the
template's ``check`` program, the close input against the template's ``reconcile.input``, and value
schemas resolved with no schema fetched."""

from __future__ import annotations

import dataclasses
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, override

import pytest

pytest.importorskip("jq")

import referencing.exceptions
from tai42_contract.states.errors import AttachConflictError, SchemaValidationError, TemplateValidationError
from tai42_contract.states.models import StateTemplateDeclarations, StateTemplateDocument, StateTemplateParameter
from tai42_contract.template import TemplatedText, TemplateRenderError

from tai42_kit.compute import ComputeWorkerLostError
from tai42_kit.states.templates import StateTemplate, attach_rules, compose_effective_schema, validate_template
from tai42_kit.states.templates.attach_rules import (
    effective_parameters,
    validate_attach_declarations,
    validate_attach_declarations_schema,
    validate_attach_path,
    validate_attach_values,
    validate_effective_parameters,
    validate_reconcile_input,
)
from tai42_kit.time_testing import poll_until_blocking
from tai42_kit.utils.data import JqBudgetExceededError
from tai42_kit.utils.data.jq_library import build_library
from tai42_kit.utils.data.jq_library_provider import pinned

from ._template_documents import template_doc

pytestmark = pytest.mark.usefixtures("empty_jq_library")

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


def test_the_defaults_filled_into_stored_values_are_the_template_s_as_it_stands_at_the_read() -> None:
    def _template(**defaults: int) -> StateTemplate:
        parameters = {name: {"schema": {"type": "integer"}, "default": value} for name, value in defaults.items()}
        return validate_template(template_doc(parameters=parameters))

    stored = {"cap": 3}
    assert effective_parameters(_template(cap=3, floor=1), stored) == {"cap": 3, "floor": 1}
    assert effective_parameters(_template(cap=9, floor=2), stored) == {"cap": 3, "floor": 2}
    assert stored == {"cap": 3}


async def test_the_declarations_check_runs_in_the_view_its_caller_binds() -> None:
    library = build_library(
        {"private.jq": "def allowed: . > 0;"},
        owners={"private.jq": "alice"},
        readers={"private.jq": frozenset({"alice"})},
    )
    template = validate_template(
        template_doc(declarations={"schema": {"type": "object"}, "check": {"content": ".n | allowed"}})
    )
    with pinned(library.view_of("alice")):
        await _validate(template, {}, {"n": 1})
    with (
        pinned(library.view_of("bob")),
        pytest.raises(TemplateValidationError, match="check failed to evaluate: allowed/0 is not defined"),
    ):
        await _validate(template, {}, {"n": 1})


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


@pytest.mark.parametrize(
    ("check", "value", "message"),
    [
        ("true", "bad", "attach declarations are invalid under template 'demo': 'bad' is not of type 'integer'"),
        (
            "false",
            1,
            "attach declarations rejected by template 'demo': the declarations violate the template's check rule",
        ),
        ('"n is too low"', 1, "attach declarations rejected by template 'demo': n is too low"),
        ('error("boom")', 1, "template 'demo' declarations check failed to evaluate: boom"),
    ],
    ids=["schema", "check-false", "check-message", "check-error"],
)
async def test_refused_declarations_name_their_reason(check: str, value: Any, message: str) -> None:
    with pytest.raises(TemplateValidationError) as excinfo:
        await _validate(_declaring(check), {}, {"n": value})
    assert str(excinfo.value) == message


async def test_a_declarations_check_that_cannot_be_rendered_is_the_template_s_refusal() -> None:
    async def _unrenderable(_text: TemplatedText) -> str:
        raise TemplateRenderError("is not a renderable template: division by zero")

    with pytest.raises(TemplateValidationError) as excinfo:
        await validate_attach_declarations(_declaring("true"), {"n": 1}, {}, _unrenderable)
    assert str(excinfo.value) == (
        "template 'demo' declarations check failed to evaluate: is not a renderable template: division by zero"
    )


def _declaring(check: str) -> StateTemplate:
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    return validate_template(template_doc(declarations={"schema": schema, "check": {"content": check}}))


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


_REASON_INPUT: dict[str, Any] = {
    "schema": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]},
    "check": {
        "content": 'if (.reason | IN($declarations.reasons[])) then true else "reason \\(.reason) is not allowed" end'
    },
}
_UPDATING = "updating the declarations of template 'demo' on state 'alerts': "


def _reconciling(close_input: dict[str, Any] | None) -> StateTemplate:
    reconcile: dict[str, Any] = {"orphans": {"content": "[]"}, "close": {"content": "[]"}}
    if close_input is not None:
        reconcile["input"] = close_input
    return validate_template(template_doc(reconcile=reconcile))


async def _admit(close_input: dict[str, Any] | None, value: Any, *, parameters: dict[str, Any] | None = None) -> None:
    await validate_reconcile_input(
        _reconciling(close_input),
        value,
        state="alerts",
        parameters=parameters or {},
        declarations={"reasons": ["late"]},
        previous={"reasons": ["early"]},
        render=_inline_content,
    )


async def test_an_admitted_close_input_passes() -> None:
    await _admit(None, {})
    await _admit(_REASON_INPUT, {"reason": "late"})
    await _admit({"schema": {"type": "object"}}, {"anything": 1})


async def test_the_close_input_check_binds_the_attachment_s_context() -> None:
    body = '$parameters.p == 1 and $declarations.reasons == ["late"] and $previous.reasons == ["early"]'
    await _admit({"schema": {}, "check": {"content": body}}, {}, parameters={"p": 1})


@pytest.mark.parametrize(
    ("close_input", "value", "message"),
    [
        (
            _REASON_INPUT,
            "x",
            f"{_UPDATING}options.close must be an object, the close input the template's reconcile declares; got str",
        ),
        (
            None,
            {"b": 1, "a": 2},
            f"{_UPDATING}template 'demo' declares no reconcile input, so options.close carries nothing; "
            "got keys ['a', 'b']",
        ),
        (
            _REASON_INPUT,
            {},
            f"{_UPDATING}the close input is invalid under the template's reconcile input schema: "
            "'reason' is a required property",
        ),
        (_REASON_INPUT, {"reason": "other"}, "reason other is not allowed"),
        (
            {"schema": {}, "check": {"content": "false"}},
            {},
            f"{_UPDATING}the close input violates the template's reconcile input check",
        ),
        (
            {"schema": {}, "check": {"content": 'error("boom")'}},
            {},
            "template 'demo' reconcile input check failed to evaluate: boom",
        ),
    ],
    ids=["not-an-object", "no-input-declared", "schema", "check-message", "check-false", "check-error"],
)
async def test_a_refused_close_input_names_its_reason(
    close_input: dict[str, Any] | None, value: Any, message: str
) -> None:
    with pytest.raises(TemplateValidationError) as excinfo:
        await _admit(close_input, value)
    assert str(excinfo.value) == message


async def test_a_close_input_check_that_cannot_be_rendered_is_the_template_s_refusal() -> None:
    async def _unrenderable(_text: TemplatedText) -> str:
        raise TemplateRenderError("is not a renderable template: division by zero")

    with pytest.raises(TemplateValidationError) as excinfo:
        await validate_reconcile_input(
            _reconciling(_REASON_INPUT),
            {"reason": "late"},
            state="alerts",
            parameters={},
            declarations={"reasons": ["late"]},
            previous={},
            render=_unrenderable,
        )
    assert str(excinfo.value) == "template 'demo' reconcile input check is not a renderable template: division by zero"


async def test_a_pool_fault_in_the_close_input_check_is_not_the_author_s_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _worker_lost(*_args: object, **_kwargs: object) -> object:
        raise ComputeWorkerLostError("the compute worker ended before it returned a result")

    monkeypatch.setattr(attach_rules, "run_jq_first", _worker_lost)
    with pytest.raises(ComputeWorkerLostError):
        await _admit(_REASON_INPUT, {"reason": "late"})


async def test_a_keyword_left_to_a_parameter_is_checked_at_the_attach() -> None:
    template = validate_template(
        template_doc(
            schema={
                "type": "object",
                "properties": {
                    "x": {"type": "string", "maxLength": {"$parameter": "most"}, "enum": {"$parameter": "of"}}
                },
            },
            parameters={"most": {"schema": {"type": "integer"}}, "of": {"schema": {"type": "array"}}},
        )
    )
    with pytest.raises(TemplateValidationError, match="attach parameter 'most' is invalid"):
        await _validate(template, {"most": "ten", "of": ["a"]}, {})
    await _validate(template, {"most": -1, "of": ["a"]}, {})
    base = {"type": "object"}
    with pytest.raises(
        SchemaValidationError, match=r"attach of template 'demo' at .*: -1 is less than the minimum of 0"
    ):
        compose_effective_schema(base, [(template, ["box"], {"most": -1, "of": ["a"]})])
    effective = compose_effective_schema(base, [(template, ["box"], {"most": 3, "of": ["a"]})])
    assert effective["properties"]["box"]["properties"]["x"] == {"type": "string", "maxLength": 3, "enum": ["a"]}


async def test_an_attach_value_under_a_decimal_limit_is_judged_by_its_text() -> None:
    limit = {"type": "number", "multipleOf": 0.01}
    template = validate_template(
        template_doc(
            schema={"type": "object", "properties": {"x": {"type": "number", "maximum": {"$parameter": "cap"}}}},
            parameters={"cap": {"schema": limit}},
            declarations={"schema": {"type": "object", "properties": {"rate": limit}}},
        )
    )
    await _validate(template, {"cap": 19.99}, {"rate": 0.07})
    with pytest.raises(TemplateValidationError, match=r"19\.999 is not a multiple of 0\.01"):
        await _validate(template, {"cap": 19.999}, {})
    with pytest.raises(TemplateValidationError, match=r"0\.075 is not a multiple of 0\.01"):
        await _validate(template, {"cap": 1}, {"rate": 0.075})
