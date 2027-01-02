"""The built-in reconciler of a template's ``reconcile`` programs at a declarations update.

``orphans`` names the open items the new declarations no longer cover: the update is refused with
the list, or, given ``options.close``, each item is closed through the ops ``close`` returns, on
the update's transaction. The close input is admitted against ``reconcile.input`` before any
program runs. Driven through :class:`StatesService` over the in-memory states store.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from tai42_contract.states.errors import StateNotFoundError, TemplateValidationError
from tai42_contract.states.models import AttachBody, StateSubject, StateTemplateDocument, WriteOrigin
from tai42_kit.compute import ComputeWorkerLostError
from tai42_kit.utils.data import JqBudgetExceededError

from tai42_skeleton.operations.errors import ValidationRejectedError
from tai42_skeleton.operations.states_door import states_door
from tai42_skeleton.states.service import reconcile as reconcile_mod
from tai42_skeleton.states.service.service import StatesService

from .._fakes.stored_programs import install_stored_programs
from .._textless_errors import textless_errors
from .fake_service_store import _STATE, _subject

pytestmark = pytest.mark.usefixtures("door_context")

_ORIGIN = WriteOrigin(consumer="c")
_UPDATING = "updating the declarations of template 'ledger' on state 'alerts'"

_ORPHANS = (
    "$declarations.allowed as $a | "
    "[(.ledger // [])[] | select(.id as $i | ($a | index($i)) == null) | {id, label: .id, since: .opened}]"
)
_CHECK = (
    "if (.reason | IN($declarations.reasons[])) then true "
    'else "reason \\(.reason) is not one the declarations allow" end'
)
_CLOSE = (
    '[{op: "remove_by_key", path: ["ledger"], key_field: "id", key: $orphan.id}, '
    '{op: "set", path: ["closed", $orphan.id], value: {reason: $input.reason, since: $orphan.since}}]'
)
_INPUT_SCHEMA = {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}
_RECONCILE: dict[str, Any] = {
    "orphans": {"content": _ORPHANS},
    "input": {"schema": _INPUT_SCHEMA, "check": {"content": _CHECK}},
    "close": {"content": _CLOSE},
}
_RECONCILE_WITHOUT_INPUT: dict[str, Any] = {"orphans": {"content": _ORPHANS}, "close": {"content": _CLOSE}}
_PARAMETERS = {"limit": 7}
_ATTACHED = {"allowed": ["a", "c"], "reasons": ["early"]}
_NARROWED = {"allowed": ["a"], "reasons": ["late"]}
_BOUND = {"parameters": _PARAMETERS, "declarations": _NARROWED, "previous": _ATTACHED}


def _template(reconcile: dict[str, Any], **sections: Any) -> StateTemplateDocument:
    entry = {"type": "object", "properties": {"id": {"type": "string"}, "opened": {"type": "integer"}}}
    lists = {"allowed": {"type": "array"}, "reasons": {"type": "array"}}
    return StateTemplateDocument.model_validate(
        {
            "name": "ledger",
            "schema": {
                "type": "object",
                "properties": {"ledger": {"type": "array", "items": entry}, "closed": {"type": "object"}},
            },
            "declarations": {"schema": {"type": "object", "properties": lists}},
            "parameters": {"limit": {"schema": {"type": "integer"}, "default": 0}},
            "reconcile": reconcile,
            **sections,
        }
    )


@pytest.fixture
def svc(monkeypatch: pytest.MonkeyPatch) -> StatesService:
    stored = {"stored-orphans": _ORPHANS, "stored-check": _CHECK, "stored-close": _CLOSE}
    return install_stored_programs(monkeypatch, stored).service


async def _attached(svc: StatesService, reconcile: dict[str, Any] = _RECONCILE, **sections: Any) -> None:
    """``ledger`` attached at ``log`` allowing ``a`` and ``c``, and one record holding both open."""
    await svc.put_declaration(_STATE)
    await svc.put_template(_template(reconcile, **sections), replace=False)
    body = AttachBody(path=["log"], parameters=_PARAMETERS, declarations=_ATTACHED)
    await svc.attach(_STATE.name, "ledger", body)
    await _seed(svc, _subject())


async def _seed(svc: StatesService, subject: StateSubject) -> None:
    ledger = [{"id": "a", "opened": 1}, {"id": "c", "opened": 2}]
    await svc.replace(_STATE.name, subject, {"log": {"ledger": ledger}}, origin=_ORIGIN)


async def _update(
    svc: StatesService, options: dict[str, Any] | None = None, declarations: dict[str, Any] | None = None
) -> None:
    await svc.update_attachment_declarations(_STATE.name, "ledger", declarations or _NARROWED, options=options)


async def _log(svc: StatesService, subject: StateSubject | None = None) -> dict[str, Any]:
    view = await svc.read(_STATE.name, subject or _subject())
    assert view is not None
    return view.data["log"]


async def _declared(svc: StatesService) -> dict[str, Any]:
    [row] = await svc.list_attachments(_STATE.name, template="ledger")
    return row["declarations"]


async def _assert_nothing_changed(svc: StatesService) -> None:
    assert await _declared(svc) == _ATTACHED
    assert await _log(svc) == {"ledger": [{"id": "a", "opened": 1}, {"id": "c", "opened": 2}]}


async def _refusal(
    svc: StatesService, options: dict[str, Any] | None = None, declarations: dict[str, Any] | None = None
) -> TemplateValidationError:
    with pytest.raises(TemplateValidationError) as excinfo:
        await _update(svc, options, declarations)
    await _assert_nothing_changed(svc)
    return excinfo.value


async def test_an_update_that_orphans_is_refused_with_the_list(svc: StatesService) -> None:
    await _attached(svc)
    refusal = await _refusal(svc)
    assert str(refusal) == (
        f"{_UPDATING} would orphan 1 open record item(s) the new declarations no longer cover: "
        "[thread:t1] c (id c). Repeat the update with options.close — the close input the template's reconcile "
        "declares ({} when it declares none) — to close them."
    )
    assert refusal.extra is not None
    assert refusal.extra["reconcile"] is True
    [orphan] = refusal.extra["orphans"]
    assert set(orphan) == {"subject", "kind", "id", "label"}
    assert (orphan["kind"], orphan["id"], orphan["label"]) == ("thread", "c", "c")


async def test_the_refusal_text_lists_twenty_items_and_the_payload_all(svc: StatesService) -> None:
    await _attached(svc)
    entries = [{"id": f"x{index:02}", "opened": 1} for index in range(23)]
    await svc.replace(_STATE.name, _subject(), {"log": {"ledger": entries}}, origin=_ORIGIN)
    with pytest.raises(TemplateValidationError) as excinfo:
        await _update(svc)
    assert "would orphan 23 open record item(s)" in str(excinfo.value)
    assert "x19 (id x19); … and 3 more. Repeat" in str(excinfo.value)
    assert excinfo.value.extra is not None
    assert len(excinfo.value.extra["orphans"]) == 23


def test_the_states_door_carries_the_structured_payload_to_the_operation_error() -> None:
    payload = {"reconcile": True, "orphans": [{"subject": "s", "id": "c"}]}
    with pytest.raises(ValidationRejectedError) as excinfo, states_door():
        raise TemplateValidationError("would orphan …", extra=payload)
    assert excinfo.value.extra == payload


async def test_the_close_input_closes_every_orphan_of_every_record(svc: StatesService) -> None:
    await _attached(svc)
    await _seed(svc, _subject(key="t2"))
    await _update(svc, {"close": {"reason": "late"}})
    assert await _declared(svc) == _NARROWED
    closed = {"ledger": [{"id": "a", "opened": 1}], "closed": {"c": {"reason": "late", "since": 2}}}
    assert await _log(svc) == closed
    assert await _log(svc, _subject(key="t2")) == closed


async def test_each_orphan_of_a_record_is_closed_over_the_record_the_previous_close_left(svc: StatesService) -> None:
    appending = '[{op: "set", path: ["closed"], value: ((.closed // {}) + {($orphan.id): (.ledger | length)})}, '
    removing = '{op: "remove_by_key", path: ["ledger"], key_field: "id", key: $orphan.id}]'
    await _attached(svc, {**_RECONCILE_WITHOUT_INPUT, "close": {"content": appending + removing}})
    await _update(svc, {"close": {}}, {"allowed": [], "reasons": []})
    assert await _log(svc) == {"ledger": [], "closed": {"a": 2, "c": 1}}


async def test_the_orphans_program_reads_the_attach_s_values(svc: StatesService) -> None:
    orphans = '[{id: "c", label: ({$parameters, $declarations, $previous} | tojson)}]'
    await _attached(svc, {**_RECONCILE_WITHOUT_INPUT, "orphans": {"content": orphans}})
    refusal = await _refusal(svc)
    assert refusal.extra is not None
    [orphan] = refusal.extra["orphans"]
    assert json.loads(orphan["label"]) == _BOUND


async def test_the_close_program_reads_the_attach_s_values_the_orphan_and_the_input(svc: StatesService) -> None:
    value = "{$parameters, $declarations, $previous, $orphan, $input}"
    close = f'[{{op: "set", path: ["closed"], value: {value}}}]'
    await _attached(svc, {**_RECONCILE, "close": {"content": close}})
    await _update(svc, {"close": {"reason": "late"}})
    assert (await _log(svc))["closed"] == {
        **_BOUND,
        "orphan": {"id": "c", "label": "c", "since": 2},
        "input": {"reason": "late"},
    }


async def test_the_input_check_reads_the_attach_s_values(svc: StatesService) -> None:
    check = "{$parameters, $declarations, $previous} | tojson"
    declared = {"schema": _INPUT_SCHEMA, "check": {"content": check}}
    await _attached(svc, {**_RECONCILE, "input": declared})
    refusal = await _refusal(svc, {"close": {"reason": "late"}})
    assert json.loads(str(refusal)) == _BOUND


async def test_an_update_that_orphans_nothing_leaves_the_records(svc: StatesService) -> None:
    await _attached(svc)
    widened = {"allowed": ["a", "c", "d"], "reasons": ["late"]}
    await _update(svc, declarations=widened)
    assert await _declared(svc) == widened
    await _update(svc, {"close": {"reason": "late"}}, widened)
    assert await _log(svc) == {"ledger": [{"id": "a", "opened": 1}, {"id": "c", "opened": 2}]}


async def test_a_template_with_no_close_input_closes_with_an_empty_object(svc: StatesService) -> None:
    await _attached(svc, _RECONCILE_WITHOUT_INPUT)
    await _update(svc, {"close": {}})
    assert await _log(svc) == {
        "ledger": [{"id": "a", "opened": 1}],
        "closed": {"c": {"reason": None, "since": 2}},
    }


@pytest.mark.parametrize(
    ("reconcile", "close_input", "message"),
    [
        (
            _RECONCILE,
            "late",
            f"{_UPDATING}: options.close must be an object, the close input the template's reconcile declares; got str",
        ),
        (
            _RECONCILE_WITHOUT_INPUT,
            {"x": 1},
            f"{_UPDATING}: template 'ledger' declares no reconcile input, so options.close carries nothing; "
            "got keys ['x']",
        ),
        (
            _RECONCILE,
            {},
            f"{_UPDATING}: the close input is invalid under the template's reconcile input schema: "
            "'reason' is a required property",
        ),
        (_RECONCILE, {"reason": "early"}, "reason early is not one the declarations allow"),
    ],
    ids=["not-an-object", "no-input-declared", "schema", "check"],
)
@pytest.mark.parametrize("allowed", [["a"], ["a", "c"]], ids=["orphaning", "orphaning-nothing"])
async def test_a_close_input_the_template_does_not_admit_is_refused(
    svc: StatesService, reconcile: dict[str, Any], close_input: Any, message: str, allowed: list[str]
) -> None:
    await _attached(svc, reconcile)
    refusal = await _refusal(svc, {"close": close_input}, {"allowed": allowed, "reasons": ["late"]})
    assert str(refusal) == message
    assert refusal.extra is None


@pytest.mark.parametrize(
    ("program", "got"),
    [
        ('"text"', "str"),
        ("[1]", "an item without a string 'id'"),
        ('[{id: 1, label: "x"}]', "an item without a string 'id'"),
        ('[{id: "x"}]', "an item without a string 'label'"),
    ],
)
async def test_orphans_of_any_other_shape_are_refused(svc: StatesService, program: str, got: str) -> None:
    await _attached(svc, {**_RECONCILE, "orphans": {"content": program}})
    refusal = await _refusal(svc)
    assert str(refusal) == f"template 'ledger' reconcile orphans must return a list of {{id, label}} objects, got {got}"


async def test_a_close_that_returns_no_list_is_refused(svc: StatesService) -> None:
    await _attached(svc, {**_RECONCILE, "close": {"content": '"text"'}})
    refusal = await _refusal(svc, {"close": {"reason": "late"}})
    assert str(refusal) == "template 'ledger' reconcile close must return a list of ops, got str"


@pytest.mark.parametrize(
    ("program", "cause"),
    [
        ("[1]", "op must be an object carrying a list path"),
        ('[{op: "set", value: 1}]', "op must be an object carrying a list path"),
        ('[{op: "drop", path: ["closed"]}]', "unknown op 'drop'"),
        (
            '[{op: "set", path: ["closed", "x"], value: 1}, {op: "set", path: ["closed", "x", "y"], value: 1}]',
            "key 'y' requires an object",
        ),
        ('[{op: "set", path: ["closed"], value: 1}]', "1 is not of type 'object'"),
        ('[{op: "remove", path: ["ledger"]}]', "admits only keyed ops or an append set"),
    ],
    ids=["not-an-op", "no-path", "unknown-op", "impossible-path", "record-schema", "write-regime"],
)
async def test_a_close_whose_ops_cannot_be_applied_is_refused(svc: StatesService, program: str, cause: str) -> None:
    regimes = [{"path": ["ledger"], "regime": "composing"}]
    await _attached(svc, {**_RECONCILE_WITHOUT_INPUT, "close": {"content": program}}, regimes=regimes)
    refusal = str(await _refusal(svc, {"close": {}}))
    assert refusal.startswith("template 'ledger' reconcile close returned ops that cannot be applied to [thread:t1]: ")
    assert cause in refusal


async def test_a_store_fault_while_closing_is_not_the_author_s_error(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _refused(*_args: object, **_kwargs: object) -> object:
        raise StateNotFoundError("state 'alerts' is not declared")

    await _attached(svc)
    monkeypatch.setattr(svc, "apply", _refused)
    with pytest.raises(RuntimeError, match=r"attach reconciler .* failed") as excinfo:
        await _update(svc, {"close": {"reason": "late"}})
    assert isinstance(excinfo.value.__cause__, StateNotFoundError)


async def test_a_close_that_fails_midway_rolls_back_every_record(svc: StatesService) -> None:
    close = 'if (.ledger | length) == 1 then error("boom") else ' + _CLOSE + " end"
    await _attached(svc, {**_RECONCILE, "close": {"content": close}})
    refusal = await _refusal(svc, {"close": {"reason": "late"}}, {"allowed": [], "reasons": ["late"]})
    assert str(refusal).startswith("template 'ledger' reconcile close failed to evaluate: ")
    assert "boom" in str(refusal)


async def test_stored_programs_reconcile_as_inline_ones(svc: StatesService) -> None:
    await _attached(
        svc,
        {
            "orphans": {"id": "stored-orphans"},
            "input": {"schema": _INPUT_SCHEMA, "check": {"id": "stored-check"}},
            "close": {"id": "stored-close"},
        },
    )
    refusal = await _refusal(svc, {"close": {"reason": "early"}})
    assert str(refusal) == "reason early is not one the declarations allow"
    await _update(svc, {"close": {"reason": "late"}})
    assert await _log(svc) == {
        "ledger": [{"id": "a", "opened": 1}],
        "closed": {"c": {"reason": "late", "since": 2}},
    }


async def test_a_program_id_the_store_lacks_is_refused_at_save(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    with pytest.raises(TemplateValidationError) as excinfo:
        await svc.put_template(_template({**_RECONCILE, "orphans": {"id": "ghost"}}), replace=False)
    assert str(excinfo.value) == "stored id 'ghost' at reconcile.orphans is not a stored template"


async def test_a_pool_fault_in_a_program_is_not_the_author_s_error(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _worker_lost(*_args: object, **_kwargs: object) -> object:
        raise ComputeWorkerLostError("the compute worker ended before it returned a result")

    await _attached(svc)
    monkeypatch.setattr(reconcile_mod, "run_jq_first", _worker_lost)
    # The attach-reconciler seam turns every fault but the author's refusal into the server's error.
    with pytest.raises(RuntimeError, match=r"attach reconciler .* failed") as excinfo:
        await _update(svc)
    assert isinstance(excinfo.value.__cause__, ComputeWorkerLostError)


@textless_errors
async def test_a_program_fault_with_no_text_is_told_by_its_type(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    async def _raises(*_args: object, **_kwargs: object) -> object:
        raise error

    await _attached(svc)
    monkeypatch.setattr(reconcile_mod, "run_jq_first", _raises)
    with pytest.raises(RuntimeError) as failed:
        await _update(svc)
    assert str(failed.value) == (
        f"attach reconciler for template 'ledger' on state 'alerts' failed: {type(error).__name__}"
    )


async def test_a_program_past_its_budget_is_the_author_s_refusal(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _budget_exceeded(*_args: object, **_kwargs: object) -> object:
        raise JqBudgetExceededError("jq evaluation exceeded 10s (JQ_TIMEOUT_SECONDS); its worker was killed")

    await _attached(svc)
    monkeypatch.setattr(reconcile_mod, "run_jq_first", _budget_exceeded)
    refusal = await _refusal(svc)
    assert str(refusal) == (
        "template 'ledger' reconcile orphans failed to evaluate: "
        "jq evaluation exceeded 10s (JQ_TIMEOUT_SECONDS); its worker was killed"
    )
