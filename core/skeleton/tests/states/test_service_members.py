"""The states service's ``template_jq`` programs (input eval + update apply) and name
resolution across attachments — driven against the in-memory ``FakeStatesStore`` (no live
database). The op_id idempotency and the composing-regime refusal that need real Postgres
semantics are pinned in ``test_store_integration.py``; this file covers the
evaluate-and-dispatch logic.
"""

from __future__ import annotations

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states.errors import (
    StateNotFoundError,
    TemplateValidationError,
    ValueValidationError,
)
from tai42_contract.states.models import AttachBody, StateTemplateDocument, WriteOrigin
from tai42_contract.template import TemplatedText
from tai42_kit.compute import ComputeWorkerLostError
from tai42_kit.states import template_jq as template_jq_mod
from tai42_kit.utils.data import JqBudgetExceededError

from tai42_skeleton.app import instance
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.service import StatesService

from .._fakes.recording_storage import MappedStorage
from .fake_service_store import _STATE, FakeStatesStore, _subject

_ORIGIN = WriteOrigin(consumer="c")

# The stored jq resources a by-id ``template_jq`` program names, keyed by id →
# its jq body. Mutable, so a test can delete an id after save to exercise the run-time
# fetch-failure door. Reset by the ``svc`` fixture.
_STORED_PROGRAMS_BASE = {
    "stored-anything-due": "(.ledger // []) | length > 0",
    "stored-add": '[{op: "set", path: ["ledger"], value: ((.ledger // []) + [$input])}]',
}
_STORED_PROGRAMS: dict[str, str] = dict(_STORED_PROGRAMS_BASE)


class _FakeResourceManager:
    """Renders a program body: inline ``content`` verbatim, or a stored ``id`` from
    ``_STORED_PROGRAMS`` — an unmapped id is the loud not-found the real manager raises."""

    epoch = 1
    generation = 0
    cache_enabled = True

    async def render_templated_text(self, text: TemplatedText, locale: str | None = None) -> str:
        if text.id is not None:
            from tai42_contract.template import TemplateNotFoundError

            if text.id not in _STORED_PROGRAMS:
                raise TemplateNotFoundError(
                    f"references stored id {text.id!r}, which could not be fetched: Template {text.id!r} not found."
                )
            return _STORED_PROGRAMS[text.id]
        assert text.content is not None
        return text.content


class _FakeStorage:
    resource_manager = _FakeResourceManager()


class _FakeApp:
    storage = _FakeStorage()


_TEMPLATE = StateTemplateDocument.model_validate(
    {
        "name": "summary",
        "schema": {
            "type": "object",
            "properties": {
                "ledger": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}}
            },
        },
        "template_jq": {
            # input-purpose programs read the record and return a value
            "anything_due": {"purpose": "input", "jq": {"content": "(.ledger // []) | length > 0"}},
            "ids": {
                "purpose": "input",
                "description": "the ledger ids",
                "jq": {"content": "[(.ledger // [])[] | .id]"},
            },
            "one": {
                "purpose": "input",
                "params": ["id"],
                "jq": {"content": "[(.ledger // [])[] | select(.id == $params.id)] | first"},
            },
            "count": {"purpose": "input", "jq": {"content": "(.ledger // []) | length"}},
            "due": {"purpose": "input", "jq": {"content": "tjq_anything_due({})"}},  # input calling a sibling input
            # update-purpose programs map the record subtree (its .) plus $input to an op batch
            "add": {
                "purpose": "update",
                "writes": [["ledger"]],
                "jq": {"content": '[{op: "set", path: ["ledger"], value: ((.ledger // []) + [$input])}]'},
            },
            "bad_shape": {"purpose": "update", "writes": [["ledger"]], "jq": {"content": '"not a list"'}},
        },
    }
)


@pytest.fixture
def svc(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    # A program body renders through the bound resource manager just before it is compiled or
    # evaluated (inline or by-id), so bind a fake for the service's lifetime and reset the
    # stored-program map each test.
    _STORED_PROGRAMS.clear()
    _STORED_PROGRAMS.update(_STORED_PROGRAMS_BASE)
    monkeypatch.setattr(instance.app._storage_registry, "_provider", MappedStorage(_STORED_PROGRAMS))
    with tai42_app.bound(_FakeApp()):
        yield StatesService(store=FakeStatesStore())  # type: ignore[arg-type]


async def _attached(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    await svc.put_template(_TEMPLATE, replace=False)
    await svc.attach(_STATE.name, "summary", AttachBody(path=[]))


async def _seed_ledger(svc: StatesService, items: list[dict[str, str]]) -> None:
    await svc.replace(_STATE.name, _subject(), {"ledger": items}, origin=_ORIGIN)


# --------------------------------------------------------------------------- #
# input programs (eval)                                                         #
# --------------------------------------------------------------------------- #
async def test_input_program_returns_a_value_over_the_record(svc: StatesService) -> None:
    await _attached(svc)
    await _seed_ledger(svc, [{"id": "a"}, {"id": "b"}])
    result = await svc.eval_template_jq(_STATE.name, _subject(), "anything_due", {})
    assert result.name == "anything_due"
    assert result.purpose == "input"
    assert result.value is True
    ids = await svc.eval_template_jq(_STATE.name, _subject(), "ids", {})
    assert ids.value == ["a", "b"]


async def test_input_program_takes_declared_params(svc: StatesService) -> None:
    await _attached(svc)
    await _seed_ledger(svc, [{"id": "a"}, {"id": "b"}])
    result = await svc.eval_template_jq(_STATE.name, _subject(), "one", {"id": "b"})
    assert result.value == {"id": "b"}


async def test_input_program_on_an_empty_record_is_not_an_error(svc: StatesService) -> None:
    await _attached(svc)
    result = await svc.eval_template_jq(_STATE.name, _subject(), "anything_due", {})
    assert result.value is False


async def test_input_program_returns_a_value_without_writing(svc: StatesService) -> None:
    await _attached(svc)
    await _seed_ledger(svc, [{"id": "a"}, {"id": "b"}])
    store: FakeStatesStore = svc._store  # type: ignore[assignment]
    before = len(store.applied_origins)
    result = await svc.eval_template_jq(_STATE.name, _subject(), "count", {})
    assert result.value == 2
    # An input program never reaches the store's apply — nothing is written.
    assert len(store.applied_origins) == before


async def test_input_program_may_call_a_sibling_input_program(svc: StatesService) -> None:
    # ``due``'s jq is ``anything_due`` — it calls the sibling input program by name.
    await _attached(svc)
    await _seed_ledger(svc, [{"id": "a"}])
    result = await svc.eval_template_jq(_STATE.name, _subject(), "due", {})
    assert result.value is True


async def test_unknown_program_is_a_not_found(svc: StatesService) -> None:
    await _attached(svc)
    with pytest.raises(StateNotFoundError, match="no template_jq 'nope'"):
        await svc.eval_template_jq(_STATE.name, _subject(), "nope", {})


async def test_undeclared_param_is_refused(svc: StatesService) -> None:
    await _attached(svc)
    with pytest.raises(ValueValidationError, match="unknown"):
        await svc.eval_template_jq(_STATE.name, _subject(), "anything_due", {"stray": 1})


async def test_eval_refuses_an_update_purpose_program(svc: StatesService) -> None:
    await _attached(svc)
    with pytest.raises(ValueValidationError, match="has purpose 'update', needs 'input'"):
        await svc.eval_template_jq(_STATE.name, _subject(), "add", {})


# --------------------------------------------------------------------------- #
# update programs (apply)                                                       #
# --------------------------------------------------------------------------- #
async def test_update_program_applies_through_the_store(svc: StatesService) -> None:
    await _attached(svc)
    await _seed_ledger(svc, [{"id": "a"}])
    result = await svc.apply_template_jq(_STATE.name, _subject(), "add", {"id": "b"}, op_id=None, origin=_ORIGIN)
    assert result.name == "add"
    assert result.applied is True
    view = await svc.read(_STATE.name, _subject())
    assert view is not None
    assert view.data["ledger"] == [{"id": "a"}, {"id": "b"}]


async def test_update_program_returning_a_non_list_is_refused(svc: StatesService) -> None:
    await _attached(svc)
    await _seed_ledger(svc, [{"id": "a"}])
    with pytest.raises(ValueValidationError, match="must return an op batch"):
        await svc.apply_template_jq(_STATE.name, _subject(), "bad_shape", None, op_id=None, origin=_ORIGIN)


async def test_unknown_update_program_is_a_not_found(svc: StatesService) -> None:
    await _attached(svc)
    with pytest.raises(StateNotFoundError, match="no template_jq 'nope'"):
        await svc.apply_template_jq(_STATE.name, _subject(), "nope", None, op_id=None, origin=_ORIGIN)


async def test_apply_refuses_an_input_purpose_program(svc: StatesService) -> None:
    await _attached(svc)
    with pytest.raises(ValueValidationError, match="has purpose 'input', needs 'update'"):
        await svc.apply_template_jq(_STATE.name, _subject(), "anything_due", None, op_id=None, origin=_ORIGIN)


_PARAMS_TEMPLATE = StateTemplateDocument.model_validate(
    {
        "name": "summary",
        "schema": {
            "type": "object",
            "properties": {
                "ledger": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}}
            },
        },
        "template_jq": {
            "put": {
                "purpose": "update",
                "params": ["id", "label"],
                "writes": [["ledger"]],
                "jq": {"content": '[{op: "set", path: ["ledger"], value: ((.ledger // []) + [$input])}]'},
            }
        },
    }
)


async def _attached_params(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    await svc.put_template(_PARAMS_TEMPLATE, replace=False)
    await svc.attach(_STATE.name, "summary", AttachBody(path=[]))


async def test_update_with_declared_params_validates_the_input_object(svc: StatesService) -> None:
    await _attached_params(svc)
    # Exact keys apply (a value may be null).
    ok = await svc.apply_template_jq(
        _STATE.name, _subject(), "put", {"id": "a", "label": None}, op_id=None, origin=_ORIGIN
    )
    assert ok.applied is True
    # A missing declared key is a loud 422.
    with pytest.raises(ValueValidationError, match="input missing"):
        await svc.apply_template_jq(_STATE.name, _subject(), "put", {"id": "a"}, op_id=None, origin=_ORIGIN)
    # An undeclared key is a loud 422.
    with pytest.raises(ValueValidationError, match="undeclared"):
        await svc.apply_template_jq(
            _STATE.name, _subject(), "put", {"id": "a", "label": "x", "extra": 1}, op_id=None, origin=_ORIGIN
        )
    # A non-object input against a params-declaring update is a loud 422.
    with pytest.raises(ValueValidationError, match="input must be an object"):
        await svc.apply_template_jq(_STATE.name, _subject(), "put", "nope", op_id=None, origin=_ORIGIN)


async def test_apply_origin_carries_the_template_jq_name(svc: StatesService) -> None:
    await _attached(svc)
    await _seed_ledger(svc, [{"id": "a"}])
    store: FakeStatesStore = svc._store  # type: ignore[assignment]
    await svc.apply_template_jq(
        _STATE.name, _subject(), "add", {"id": "b"}, op_id=None, origin=WriteOrigin(meta={"template_jq": "add"})
    )
    # The completed origin the store recorded carries the generic ``{"template_jq": ...}`` provenance.
    assert store.applied_origins[-1].meta == {"template_jq": "add"}


# --------------------------------------------------------------------------- #
# name resolution across attachments                                            #
# --------------------------------------------------------------------------- #
async def test_program_declared_by_two_templates_is_ambiguous_and_qualifies(svc: StatesService) -> None:
    dup = {"a": {"purpose": "input", "jq": {"content": "1"}}}
    m1 = StateTemplateDocument.model_validate(
        {"name": "one", "schema": {"type": "object", "properties": {"p": {"type": "integer"}}}, "template_jq": dup}
    )
    m2 = StateTemplateDocument.model_validate(
        {"name": "two", "schema": {"type": "object", "properties": {"q": {"type": "integer"}}}, "template_jq": dup}
    )
    await svc.put_declaration(_STATE)
    await svc.put_template(m1, replace=False)
    await svc.put_template(m2, replace=False)
    await svc.attach(_STATE.name, "one", AttachBody(path=["x"]))
    await svc.attach(_STATE.name, "two", AttachBody(path=["y"]))
    # An unqualified name two attached templates declare is ambiguous.
    with pytest.raises(ValueValidationError, match="more than one template"):
        await svc.eval_template_jq(_STATE.name, _subject(), "a", {})
    # The qualified ``<template>.<name>`` form resolves it to the named attachment.
    result = await svc.eval_template_jq(_STATE.name, _subject(), "one.a", {})
    assert result.name == "one.a"
    assert result.value == 1


async def test_qualified_name_on_an_unattached_template_is_a_not_found(svc: StatesService) -> None:
    await _attached(svc)
    with pytest.raises(StateNotFoundError, match="'ghost' is not attached"):
        await svc.eval_template_jq(_STATE.name, _subject(), "ghost.anything_due", {})


async def test_qualified_unknown_program_on_an_attached_template_is_a_not_found(svc: StatesService) -> None:
    await _attached(svc)
    with pytest.raises(StateNotFoundError, match="declares no template_jq 'nope'"):
        await svc.eval_template_jq(_STATE.name, _subject(), "summary.nope", {})


# --------------------------------------------------------------------------- #
# loud-error branches (never a silent degrade)                                  #
# --------------------------------------------------------------------------- #
async def test_program_evaluation_failure_is_loud(svc: StatesService) -> None:
    template = StateTemplateDocument.model_validate(
        {
            "name": "boom",
            "schema": {"type": "object", "properties": {"ledger": {"type": "array"}}},
            "template_jq": {"bad": {"purpose": "input", "jq": {"content": '.ledger | error("kaboom")'}}},
        }
    )
    await svc.put_declaration(_STATE)
    await svc.put_template(template, replace=False)
    await svc.attach(_STATE.name, "boom", AttachBody(path=[]))
    await svc.replace(_STATE.name, _subject(), {"ledger": []}, origin=_ORIGIN)
    with pytest.raises(ValueValidationError, match="failed to evaluate"):
        await svc.eval_template_jq(_STATE.name, _subject(), "bad", {})


async def _worker_lost(*_args: object, **_kwargs: object) -> object:
    raise ComputeWorkerLostError("the compute worker ended before it returned a result")


async def test_a_pool_fault_in_an_input_program_is_not_the_author_s_error(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _attached(svc)
    monkeypatch.setattr(template_jq_mod, "run_jq_first", _worker_lost)
    with pytest.raises(ComputeWorkerLostError):
        await svc.eval_template_jq(_STATE.name, _subject(), "count", {})


async def test_a_pool_fault_in_an_update_program_is_not_the_author_s_error(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _attached(svc)
    monkeypatch.setattr(template_jq_mod, "run_jq_first", _worker_lost)
    with pytest.raises(ComputeWorkerLostError):
        await svc.apply_template_jq(_STATE.name, _subject(), "add", {"id": "b"}, op_id=None, origin=_ORIGIN)


async def _budget_exceeded(*_args: object, **_kwargs: object) -> object:
    raise JqBudgetExceededError("jq evaluation exceeded 10s (JQ_TIMEOUT_SECONDS); its worker was killed")


async def test_an_input_program_past_its_budget_is_the_author_s_refusal(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _attached(svc)
    monkeypatch.setattr(template_jq_mod, "run_jq_first", _budget_exceeded)
    with pytest.raises(ValueValidationError) as excinfo:
        await svc.eval_template_jq(_STATE.name, _subject(), "count", {})
    assert str(excinfo.value) == (
        "template_jq 'count' on template 'summary' failed to evaluate: "
        "jq evaluation exceeded 10s (JQ_TIMEOUT_SECONDS); its worker was killed"
    )


async def test_an_update_program_past_its_budget_is_the_author_s_refusal(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _attached(svc)
    monkeypatch.setattr(template_jq_mod, "run_jq_first", _budget_exceeded)
    with pytest.raises(ValueValidationError, match=r"^template_jq 'add' on template 'summary' failed to evaluate: "):
        await svc.apply_template_jq(_STATE.name, _subject(), "add", {"id": "b"}, op_id=None, origin=_ORIGIN)


async def test_a_save_time_compile_past_its_budget_is_the_author_s_refusal(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _compile_budget_exceeded(*_args: object, **_kwargs: object) -> None:
        raise JqBudgetExceededError("jq compile exceeded 10s (JQ_TIMEOUT_SECONDS); its worker was killed")

    template = StateTemplateDocument.model_validate(
        {
            "name": "byid",
            "schema": {"type": "object", "properties": {"ledger": {"type": "array"}}},
            "template_jq": {"any_due": {"purpose": "input", "jq": {"id": "stored-anything-due"}}},
        }
    )
    await svc.put_declaration(_STATE)
    monkeypatch.setattr(template_jq_mod, "compile_check", _compile_budget_exceeded)
    with pytest.raises(TemplateValidationError) as excinfo:
        await svc.put_template(template, replace=False)
    assert str(excinfo.value) == (
        "template 'byid' template_jq 'any_due' is refused: "
        "jq compile exceeded 10s (JQ_TIMEOUT_SECONDS); its worker was killed"
    )


# --------------------------------------------------------------------------- #
# by-id program bodies (a stored resource holds the jq)                         #
# --------------------------------------------------------------------------- #
async def test_input_program_by_id_resolves_and_evaluates(svc: StatesService) -> None:
    # An input program whose body is a stored ``id`` renders to its jq immediately before it
    # evaluates, over the subject's record.
    template = StateTemplateDocument.model_validate(
        {
            "name": "byid",
            "schema": {"type": "object", "properties": {"ledger": {"type": "array"}}},
            "template_jq": {"any_due": {"purpose": "input", "jq": {"id": "stored-anything-due"}}},
        }
    )
    await svc.put_declaration(_STATE)
    await svc.put_template(template, replace=False)
    await svc.attach(_STATE.name, "byid", AttachBody(path=[]))
    await svc.replace(_STATE.name, _subject(), {"ledger": [{"id": "a"}]}, origin=_ORIGIN)
    result = await svc.eval_template_jq(_STATE.name, _subject(), "any_due", {})
    assert result.value is True


async def test_update_program_by_id_reads_input_variable_and_applies(svc: StatesService) -> None:
    # A by-id UPDATE program renders to its jq immediately before it applies; its ``.`` is the
    # record subtree and the adapter's input is bound as ``$input`` (the shipped ``agenda``
    # template is all inline, so the by-id update path is exercised only here). It uploads
    # (compiles with ``$input`` declared) and runs, folding ``$input`` into the record.
    template = StateTemplateDocument.model_validate(
        {
            "name": "byid",
            "schema": {"type": "object", "properties": {"ledger": {"type": "array"}}},
            "template_jq": {"add": {"purpose": "update", "writes": [["ledger"]], "jq": {"id": "stored-add"}}},
        }
    )
    await svc.put_declaration(_STATE)
    await svc.put_template(template, replace=False)
    await svc.attach(_STATE.name, "byid", AttachBody(path=[]))
    await svc.replace(_STATE.name, _subject(), {"ledger": [{"id": "a"}]}, origin=_ORIGIN)
    result = await svc.apply_template_jq(_STATE.name, _subject(), "add", {"id": "b"}, op_id=None, origin=_ORIGIN)
    assert result.applied is True
    view = await svc.read(_STATE.name, _subject())
    assert view is not None
    assert view.data["ledger"] == [{"id": "a"}, {"id": "b"}]


async def test_input_program_naming_input_variable_is_refused(svc: StatesService) -> None:
    # An input-purpose program's variable set is its ``$params``/``$parameters``/``$declarations``
    # only — never ``$input`` (that belongs to the update purpose). Naming ``$input`` is an
    # undeclared reference the compile refuses at upload, loudly.
    template = StateTemplateDocument.model_validate(
        {
            "name": "byid",
            "schema": {"type": "object", "properties": {"ledger": {"type": "array"}}},
            "template_jq": {"peek": {"purpose": "input", "jq": {"content": "$input.id"}}},
        }
    )
    await svc.put_declaration(_STATE)
    with pytest.raises(TemplateValidationError, match=r"^template 'byid' template_jq 'peek' is refused: "):
        await svc.put_template(template, replace=False)


_BY_ID_WITH_A_SECOND_INPUT = StateTemplateDocument.model_validate(
    {
        "name": "byid",
        "schema": {"type": "object", "properties": {"ledger": {"type": "array"}}},
        "template_jq": {
            "any_due": {"purpose": "input", "jq": {"id": "stored-anything-due"}},
            "second": {"purpose": "input", "jq": {"id": "stored-second"}},
        },
    }
)


async def test_a_by_id_input_program_rendering_empty_is_refused_at_save_naming_it(svc: StatesService) -> None:
    _STORED_PROGRAMS["stored-second"] = ""
    await svc.put_declaration(_STATE)
    with pytest.raises(TemplateValidationError) as excinfo:
        await svc.put_template(_BY_ID_WITH_A_SECOND_INPUT, replace=False)
    assert str(excinfo.value) == (
        "template 'byid' template_jq 'second' is refused: jq: the expression is empty (try \".\")"
    )


async def test_a_by_id_input_program_rendering_a_syntax_error_is_refused_at_save_naming_it(svc: StatesService) -> None:
    _STORED_PROGRAMS["stored-second"] = "("
    await svc.put_declaration(_STATE)
    with pytest.raises(TemplateValidationError) as excinfo:
        await svc.put_template(_BY_ID_WITH_A_SECOND_INPUT, replace=False)
    assert str(excinfo.value).startswith("template 'byid' template_jq 'second' is refused: jq: error: syntax error")


async def test_an_inline_input_program_with_a_syntax_error_is_refused_at_upload_naming_it(svc: StatesService) -> None:
    template = StateTemplateDocument.model_validate(
        {
            "name": "inline",
            "schema": {"type": "object", "properties": {"ledger": {"type": "array"}}},
            "template_jq": {
                "a": {"purpose": "input", "jq": {"content": "."}},
                "b": {"purpose": "input", "jq": {"content": "# x"}},
            },
        }
    )
    await svc.put_declaration(_STATE)
    with pytest.raises(TemplateValidationError) as excinfo:
        await svc.put_template(template, replace=False)
    # The same refusal the save door gives a by-id program.
    assert str(excinfo.value).startswith("template 'inline' template_jq 'b' is refused: jq: error: syntax error")


async def test_a_sibling_input_program_rendering_empty_at_run_time_leaves_the_others_running(
    svc: StatesService,
) -> None:
    # The stored body is valid at save, then is emptied before the other program runs: that
    # program's evaluation prelude carries no def for the empty one, so it still runs.
    _STORED_PROGRAMS["stored-second"] = "."
    await svc.put_declaration(_STATE)
    await svc.put_template(_BY_ID_WITH_A_SECOND_INPUT, replace=False)
    await svc.attach(_STATE.name, "byid", AttachBody(path=[]))
    await svc.replace(_STATE.name, _subject(), {"ledger": [{"id": "a"}]}, origin=_ORIGIN)
    _STORED_PROGRAMS["stored-second"] = ""
    result = await svc.eval_template_jq(_STATE.name, _subject(), "any_due", {})
    assert result.value is True


async def test_input_program_by_id_unfetchable_is_loud_at_save(svc: StatesService) -> None:
    # A by-id body the store does not hold fails the SAVE loudly, naming the site and the id.
    template = StateTemplateDocument.model_validate(
        {
            "name": "byid",
            "schema": {"type": "object", "properties": {"ledger": {"type": "array"}}},
            "template_jq": {"any_due": {"purpose": "input", "jq": {"id": "ghost"}}},
        }
    )
    await svc.put_declaration(_STATE)
    with pytest.raises(TemplateValidationError) as excinfo:
        await svc.put_template(template, replace=False)
    assert str(excinfo.value) == "stored id 'ghost' at template_jq.any_due.jq is not a stored template"


async def test_input_program_by_id_unfetchable_at_run_time_is_loud(svc: StatesService) -> None:
    # The resource exists at save (so the compile passes), then is removed before the program
    # runs: the run-time render is a LOUD refusal naming the program and the id, never a silent
    # skip.
    template = StateTemplateDocument.model_validate(
        {
            "name": "byid",
            "schema": {"type": "object", "properties": {"ledger": {"type": "array"}}},
            "template_jq": {"any_due": {"purpose": "input", "jq": {"id": "stored-anything-due"}}},
        }
    )
    await svc.put_declaration(_STATE)
    await svc.put_template(template, replace=False)
    await svc.attach(_STATE.name, "byid", AttachBody(path=[]))
    await svc.replace(_STATE.name, _subject(), {"ledger": [{"id": "a"}]}, origin=_ORIGIN)
    del _STORED_PROGRAMS["stored-anything-due"]
    with pytest.raises(
        TemplateValidationError,
        match=r"template 'byid' template_jq 'any_due' references stored id 'stored-anything-due'",
    ):
        await svc.eval_template_jq(_STATE.name, _subject(), "any_due", {})
