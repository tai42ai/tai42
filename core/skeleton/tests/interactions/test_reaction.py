"""The mid-form reaction chokepoint ``react``: open-check, type caps, handler identity/deadline,
form-update validation, and statelessness — the one seam every reaction door reaches."""

from __future__ import annotations

import asyncio
import traceback
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.channels import AnswerClaim, AnswerClaimOutcome
from tai42_contract.interactions import (
    AnswerFormat,
    FormReactionClosedError,
    FormReactionError,
    FormReactionHandlerError,
    FormReactionRequestError,
    InteractionRequest,
    QuestionFormat,
    SubmittedEvent,
)
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_kit.utils.run_bound import bounded_run, run_bound

from tai42_skeleton.conversations import manual_inbound
from tai42_skeleton.interactions import continuation_frame, reaction_failed
from tai42_skeleton.interactions import reaction as reaction_module
from tai42_skeleton.interactions.answer_check import check_answer
from tai42_skeleton.interactions.continuation_frame import CONTINUATION_DOOR
from tai42_skeleton.interactions.declined_submit import SubmittedCheckRejectedError
from tai42_skeleton.interactions.reaction import (
    _declared_slots,
    _normalize_event,
    _types_only_schema,
    _validate_update,
    _validate_update_display,
    _validate_update_errors,
    _validate_update_options,
    _validate_update_values,
    enforce_submitted_check,
    react,
)
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.states.context import current_state_context

from .._interactions_store import configure_interactions_store
from ._continuation_support import bind_no_identity

_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "slot": {"type": "string", "enum": ["9am", "10am"]},
        "tags": {"type": "array", "items": {"type": "string"}},
        "n": {"type": "integer"},
    },
}


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    configure_interactions_store(monkeypatch)


@pytest.fixture
def wired(monkeypatch, fake_redis, fake_client_ctx):
    settings = InteractionsSettings()
    for module in (reaction_module, reaction_failed):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        monkeypatch.setattr(module, "interactions_settings", lambda: settings)
    store = InteractionStore(settings.key_prefix)
    return SimpleNamespace(settings=settings, store=store, fake=fake_redis, monkeypatch=monkeypatch)


def _reacting(
    store: InteractionStore,
    *,
    iid: str = "r1",
    reactions: dict | None = None,
    reaction_tool: str | None = "react_tool",
    schema: dict | None = None,
    pages: list[dict] | None = None,
    data: dict | None = None,
    state_context: StateContext | None = None,
) -> InteractionRequest:
    now = datetime.now(UTC)
    future = now + timedelta(hours=1)
    payload: dict = {"schema": schema or _SCHEMA}
    if pages is not None:
        payload["pages"] = pages
    if data is not None:
        payload["data"] = data
    if reactions is not None:
        payload["reactions"] = reactions
    overrides: dict = {}
    if reaction_tool is not None:
        overrides = {
            "mode": "async",
            "continuation_tool": "resume",
            "continuation_identity": "svc-key",
            "expiry_at": future,
            "reaction_tool": reaction_tool,
            "continuation_state_context": state_context,
        }
    return InteractionRequest(
        interaction_id=iid,
        group_id="rg",
        question="?",
        answer_format=AnswerFormat.FORM,
        format_payload=payload,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=future,
        **overrides,
    )


def _stub_handler(monkeypatch, *, returns=None, captured=None):
    async def _run(**kwargs):
        if captured is not None:
            captured.update(kwargs)
        return {} if returns is None else returns

    monkeypatch.setattr(reaction_module, "_run_reaction", _run)


# --- open check -----------------------------------------------------------------------


async def test_react_on_missing_interaction_is_closed(wired):
    with pytest.raises(FormReactionClosedError):
        await react("missing", {"kind": "submitted"}, {}, locale=None)


async def test_react_on_static_form_is_closed(wired):
    # A non-reacting (static) form carries no reaction_tool: the chokepoint refuses it.
    await wired.store.add(wired.fake, _reacting(wired.store, reaction_tool=None), idle_ttl=86400)
    with pytest.raises(FormReactionClosedError, match="not a reacting form"):
        await react("r1", {"kind": "submitted"}, {}, locale=None)


async def test_react_on_answered_interaction_is_closed(wired, monkeypatch):
    from tai42_contract.interactions import InteractionResponse

    await wired.store.add(wired.fake, _reacting(wired.store, reactions={"field_changed": ["name"]}), idle_ttl=86400)
    await wired.store.record_answer(
        wired.fake,
        InteractionResponse(interaction_id="r1", answer={}, answered_by="x", answered_at=datetime.now(UTC)),
        "rg",
        reply_ttl=60,
        continuation_horizon=60,
        continuation_first_attempt_at_ms=int(datetime.now(UTC).timestamp() * 1000),
    )
    _stub_handler(monkeypatch)
    with pytest.raises(FormReactionClosedError):
        await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)


# --- event + partial-value validation -------------------------------------------------


async def test_event_naming_undeclared_trigger_is_a_request_error(wired, monkeypatch):
    await wired.store.add(wired.fake, _reacting(wired.store, reactions={"field_changed": ["name"]}), idle_ttl=86400)
    _stub_handler(monkeypatch)
    with pytest.raises(FormReactionRequestError, match="not a declared field trigger"):
        await react("r1", {"kind": "field_changed", "field": "slot"}, {"name": "x"}, locale=None)


async def test_a_typed_event_from_an_in_process_caller_reaches_the_handler_as_its_wire_dict(wired, monkeypatch):
    # A neutral in-process caller passes the contract event model; the handler receives the same
    # ``{kind, field}`` dict an HTTP door's body produces.
    from tai42_contract.interactions import FieldChangedEvent

    await wired.store.add(wired.fake, _reacting(wired.store, reactions={"field_changed": ["name"]}), idle_ttl=86400)
    captured: dict = {}
    _stub_handler(monkeypatch, captured=captured)
    await react("r1", FieldChangedEvent(field="name"), {"name": "x"}, locale=None)
    assert captured["event"] == {"kind": "field_changed", "field": "name"}


async def test_partial_values_are_type_checked(wired, monkeypatch):
    await wired.store.add(wired.fake, _reacting(wired.store, reactions={"field_changed": ["name"]}), idle_ttl=86400)
    _stub_handler(monkeypatch)
    with pytest.raises(FormReactionRequestError, match="do not fit the schema"):
        await react("r1", {"kind": "field_changed", "field": "name"}, {"n": "not-an-int"}, locale=None)


async def test_partial_values_allow_a_subset_and_a_reaction_fed_choice(wired, monkeypatch):
    # Partial (not every field) is fine, and a choice field's membership is NOT enforced here.
    await wired.store.add(
        wired.fake,
        _reacting(wired.store, reactions={"field_changed": ["slot"], "choices": ["slot"], "submitted": True}),
        idle_ttl=86400,
    )
    _stub_handler(monkeypatch)
    assert await react("r1", {"kind": "field_changed", "field": "slot"}, {"slot": "not-in-enum"}, locale=None) == {}


# --- identity + args passed -----------------------------------------------------------


async def test_handler_receives_stored_identity_and_normalized_event(wired, monkeypatch):
    captured: dict = {}
    await wired.store.add(wired.fake, _reacting(wired.store, reactions={"field_changed": ["name"]}), idle_ttl=86400)
    _stub_handler(monkeypatch, returns={"values": {"name": "Al"}}, captured=captured)
    update = await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)
    assert update == {"values": {"name": "Al"}}
    assert captured["identity"] == "svc-key"  # the STORED continuation identity
    assert captured["reaction_tool"] == "react_tool"
    assert captured["event"] == {"kind": "field_changed", "field": "name"}
    assert captured["values"] == {"name": "x"}


async def test_handler_runs_as_the_parks_run_under_the_continuation_door(wired, monkeypatch):
    # The park entered through another door; its handler runs under ``continuation`` with the
    # park's captured candidates, thread and actor, its stored identity rebound.
    park_context = StateContext(
        door="channel:web",
        candidates=SubjectCandidates(target_kind="agent", target_name="probe-target", by_kind={"account": "acct-1"}),
        thread="thread-1",
        actor="alice",
        turn_id="turn-1",
    )
    await wired.store.add(
        wired.fake,
        _reacting(wired.store, reactions={"field_changed": ["name"]}, state_context=park_context),
        idle_ttl=86400,
    )
    bound: list[str] = []
    seen: list[StateContext | None] = []

    @asynccontextmanager
    async def _bind(identity, *, bound_fingerprint="", door, owner):
        bound.append(identity)
        yield

    async def _read_context(tool, args, continues_chain=None):
        seen.append(current_state_context())
        return {}

    monkeypatch.setattr(continuation_frame, "bind_execution_identity", _bind)
    monkeypatch.setattr(reaction_module, "tai42_app", SimpleNamespace(tools=SimpleNamespace(run_tool=_read_context)))

    await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)

    assert bound == ["svc-key"]
    assert seen == [park_context.model_copy(update={"door": CONTINUATION_DOOR.name})]


# --- update validation ----------------------------------------------------------------


async def test_update_naming_undeclared_field_is_a_handler_error(wired, monkeypatch):
    await wired.store.add(wired.fake, _reacting(wired.store, reactions={"field_changed": ["name"]}), idle_ttl=86400)
    _stub_handler(monkeypatch, returns={"values": {"ghost": "x"}})
    with pytest.raises(FormReactionHandlerError, match="undeclared fields"):
        await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)


async def test_update_null_value_clears_a_declared_field(wired, monkeypatch):
    await wired.store.add(wired.fake, _reacting(wired.store, reactions={"field_changed": ["name"]}), idle_ttl=86400)
    _stub_handler(monkeypatch, returns={"values": {"name": None, "tags": None, "n": None}})
    update = await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)
    assert update == {"values": {"name": None, "tags": None, "n": None}}


async def test_update_null_value_on_an_undeclared_field_is_a_handler_error(wired, monkeypatch):
    await wired.store.add(wired.fake, _reacting(wired.store, reactions={"field_changed": ["name"]}), idle_ttl=86400)
    _stub_handler(monkeypatch, returns={"values": {"ghost": None}})
    with pytest.raises(FormReactionHandlerError, match="undeclared fields"):
        await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)


async def test_update_non_null_wrong_type_beside_a_clear_is_a_handler_error(wired, monkeypatch):
    await wired.store.add(wired.fake, _reacting(wired.store, reactions={"field_changed": ["name"]}), idle_ttl=86400)
    _stub_handler(monkeypatch, returns={"values": {"name": None, "n": "many"}})
    with pytest.raises(FormReactionHandlerError, match="not of the type of fields"):
        await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)


async def test_update_options_require_an_option_bearing_field(wired, monkeypatch):
    await wired.store.add(wired.fake, _reacting(wired.store, reactions={"field_changed": ["name"]}), idle_ttl=86400)
    _stub_handler(monkeypatch, returns={"options": {"name": [{"value": "x"}]}})
    with pytest.raises(FormReactionHandlerError, match="options for 'name' require a choice field"):
        await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)


async def test_update_options_on_a_choice_field_pass(wired, monkeypatch):
    await wired.store.add(
        wired.fake,
        _reacting(wired.store, reactions={"field_changed": ["name"], "choices": ["slot"], "submitted": True}),
        idle_ttl=86400,
    )
    _stub_handler(monkeypatch, returns={"options": {"slot": [{"value": "11am", "label": "11 am"}]}})
    assert await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None) == {
        "options": {"slot": [{"value": "11am", "label": "11 am"}]}
    }


_REFERRED = {
    "type": "object",
    "$defs": {"times": {"enum": ["9am", "10am"]}},
    "properties": {
        "name": {"type": "string"},
        "slots": {"type": "array", "items": {"type": "string", "$ref": "#/$defs/times"}},
    },
}


@pytest.mark.parametrize(("schema", "field"), [(_SCHEMA, "slot"), (_REFERRED, "slots")], ids=["own", "by reference"])
async def test_a_choice_added_to_a_field_not_named_in_choices_is_refused_at_the_update(
    wired, monkeypatch, schema, field
):
    request = _reacting(wired.store, reactions={"field_changed": ["name"]}, schema=schema)
    await wired.store.add(wired.fake, request, idle_ttl=86400)
    _stub_handler(monkeypatch, returns={"options": {field: [{"value": "9am"}, {"value": "11am"}]}})
    with pytest.raises(FormReactionHandlerError, match=rf"not named in reactions\.choices: \['{field}'\]$"):
        await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)


@pytest.mark.parametrize(
    ("data", "field", "listed"),
    [
        (None, "slot", [{"value": "10am"}]),
        (None, "slot", [{"value": "10am", "label": "Ten"}, {"value": "9am"}]),
        ({"values": {}, "options": {"slot": [{"value": "noon"}, {"value": "1pm"}]}}, "slot", [{"value": "noon"}]),
        (None, "tags", [{"value": "x"}]),
    ],
    ids=["fewer", "reordered and relabelled", "fewer of the send's own", "for a field sent with no list"],
)
async def test_a_list_adding_no_choice_is_taken_and_its_pick_accepted(wired, monkeypatch, data, field, listed):
    request = _reacting(wired.store, reactions={"field_changed": ["name"]}, data=data)
    await wired.store.add(wired.fake, request, idle_ttl=86400)
    _stub_handler(monkeypatch, returns={"options": {field: listed}})
    update = await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)
    assert update == {"options": {field: listed}}
    question = QuestionFormat(answer_format=AnswerFormat.FORM, format_payload=request.format_payload)
    answer = {field: [listed[0]["value"]] if field == "tags" else listed[0]["value"]}
    assert check_answer(question, answer) == answer


async def test_update_display_requires_a_declared_slot(wired, monkeypatch):
    pages = [
        {
            "title": "P",
            "elements": [
                {"kind": "body", "slot": "total"},
                {"kind": "field", "name": "name"},
                {"kind": "field", "name": "slot"},
                {"kind": "field", "name": "tags"},
                {"kind": "field", "name": "n"},
            ],
        }
    ]
    await wired.store.add(
        wired.fake,
        _reacting(wired.store, reactions={"field_changed": ["name"]}, pages=pages),
        idle_ttl=86400,
    )
    _stub_handler(monkeypatch, returns={"display": {"ghost": "x"}})
    with pytest.raises(FormReactionHandlerError, match="undeclared slots"):
        await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)
    _stub_handler(monkeypatch, returns={"display": {"total": "$5"}})
    assert await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None) == {
        "display": {"total": "$5"}
    }


# --- statelessness --------------------------------------------------------------------


async def test_react_never_touches_the_durable_record(wired, monkeypatch):
    await wired.store.add(wired.fake, _reacting(wired.store, reactions={"field_changed": ["name"]}), idle_ttl=86400)
    _stub_handler(monkeypatch, returns={"values": {"name": "Al"}})
    await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)
    state = await wired.store.get_state(wired.fake, "r1")
    assert state is not None
    assert state.status == "pending"  # never resolved
    assert state.response is None  # no answer recorded


# --- the handler run: deadline + raise surface loudly ---------------------------------


async def _run_with_tool(monkeypatch, run_tool, *, deadline):
    monkeypatch.setattr(continuation_frame, "bind_execution_identity", bind_no_identity)
    monkeypatch.setattr(reaction_module, "tai42_app", SimpleNamespace(tools=SimpleNamespace(run_tool=run_tool)))
    return await reaction_module._run_reaction(
        reaction_tool="react_tool",
        identity="svc-key",
        fingerprint=None,
        state_ctx=None,
        asked_by=[],
        record_frames=(),
        interaction_id="r1",
        event={"kind": "submitted"},
        values={},
        deadline=deadline,
    )


@pytest.mark.parametrize(("own", "deadline"), [({}, 7.0), ({"deadline_seconds": 25}, 25), ({"deadline_seconds": 2}, 2)])
async def test_a_reaction_runs_under_the_forms_own_deadline_else_the_installations(wired, monkeypatch, own, deadline):
    monkeypatch.setattr(wired.settings, "reaction_deadline_seconds", 7.0)
    request = _reacting(wired.store, reactions={"field_changed": ["name"], "submitted": True, **own})
    await wired.store.add(wired.fake, request, idle_ttl=86400)
    picked: dict = {}
    _stub_handler(monkeypatch, captured=picked)
    await react("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)
    assert picked["deadline"] == deadline

    submitted: dict = {}
    _stub_handler(monkeypatch, captured=submitted)
    await enforce_submitted_check("r1", AnswerFormat.FORM, request.format_payload, {"name": "x"})
    assert submitted["deadline"] == deadline


async def test_handler_deadline_surfaces_loudly(monkeypatch):
    async def _slow(tool, args, continues_chain=None):
        await asyncio.sleep(1)

    with pytest.raises(FormReactionHandlerError, match="deadline"):
        await _run_with_tool(monkeypatch, _slow, deadline=0.01)


async def test_a_handler_that_handles_its_cut_fails_with_its_own_error(monkeypatch):
    # The handler is cut ahead of the deadline and reads that its time is spent, so its own
    # failure handling runs, and what it raises is why the reaction failed.
    cut: list[bool] = []
    own = RuntimeError("the handler's own failure")

    async def _handles(tool, args, continues_chain=None):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            bound = run_bound()
            assert bound is not None
            cut.append(bound.timed_out())
            raise own from None

    with pytest.raises(FormReactionHandlerError, match="'react_tool' failed") as caught:
        await _run_with_tool(monkeypatch, _handles, deadline=0.1)
    assert cut == [True]
    assert caught.value.__cause__ is own


async def test_a_handler_s_own_timeout_error_is_a_failure_not_the_deadline(monkeypatch):
    async def _own_timeout(tool, args, continues_chain=None):
        raise TimeoutError("a service the handler called")

    with pytest.raises(FormReactionHandlerError, match="'react_tool' failed"):
        await _run_with_tool(monkeypatch, _own_timeout, deadline=30)


async def test_the_deadline_holds_for_a_reaction_inside_a_longer_bounded_run(monkeypatch):
    # A tool call may answer or react to a form inside its own turn's budget: the handler still
    # ends at the reaction's deadline, and the turn around it goes on.
    async def _slow(tool, args, continues_chain=None):
        await asyncio.sleep(30)

    async with bounded_run(30) as turn:
        with pytest.raises(FormReactionHandlerError, match="deadline"):
            await _run_with_tool(monkeypatch, _slow, deadline=0.05)
        assert turn.timed_out() is False


async def test_handler_raise_surfaces_loudly(monkeypatch):
    async def _boom(tool, args, continues_chain=None):
        raise RuntimeError("handler blew up")

    with pytest.raises(FormReactionHandlerError, match="failed"):
        await _run_with_tool(monkeypatch, _boom, deadline=5)


async def test_a_handler_that_raises_is_told_by_no_reason(monkeypatch):
    async def _boom(tool, args, continues_chain=None):
        raise RuntimeError("handler blew up")

    with pytest.raises(FormReactionHandlerError) as caught:
        await _run_with_tool(monkeypatch, _boom, deadline=5)
    assert "failed" in str(caught.value)
    assert caught.value.reason == ""


def test_submitted_check_rejection_is_a_contract_reaction_error_with_its_message_as_reason():
    error = SubmittedCheckRejectedError("r1", {"name": "taken"})
    assert isinstance(error, FormReactionError)
    assert error.errors == {"name": "taken"}
    assert error.reason == str(error)


async def test_handler_returns_the_tool_result(monkeypatch):
    async def _ok(tool, args, continues_chain=None):
        return {"values": {"name": "Al"}}

    assert await _run_with_tool(monkeypatch, _ok, deadline=5) == {"values": {"name": "Al"}}


# --- pure helpers ---------------------------------------------------------------------


def test_types_only_schema_strips_enum_and_required():
    out = _types_only_schema({"type": "object", "required": ["slot"], "properties": _SCHEMA["properties"]})
    assert "required" not in out
    assert out["additionalProperties"] is False
    assert "enum" not in out["properties"]["slot"]


def test_normalize_event_rejects_unknown_kind():
    from tai42_contract.interactions import FormReactions

    with pytest.raises(FormReactionRequestError, match="invalid reaction event"):
        _normalize_event({"kind": "wiggled"}, FormReactions(field_changed=["name"]))


def test_normalize_event_rejects_an_extra_key():
    from tai42_contract.interactions import FormReactions

    with pytest.raises(FormReactionRequestError, match="invalid reaction event"):
        _normalize_event({"kind": "field_changed", "field": "name", "page": "p"}, FormReactions(field_changed=["name"]))


def test_validate_update_rejects_unknown_keys():
    with pytest.raises(FormReactionHandlerError, match="unknown keys"):
        _validate_update({"nope": 1}, _SCHEMA, {})


async def test_react_rejects_non_object_values(wired, monkeypatch):
    await wired.store.add(wired.fake, _reacting(wired.store, reactions={"field_changed": ["name"]}), idle_ttl=86400)
    _stub_handler(monkeypatch)
    with pytest.raises(FormReactionRequestError, match="values must be an object"):
        await react("r1", {"kind": "field_changed", "field": "name"}, ["not", "a", "dict"], locale=None)


def test_an_updates_times_are_returned_in_the_spelling_a_control_takes():
    schema = {"type": "object", "properties": {"at": {"type": "string", "format": "time"}, "to": {"type": "string"}}}
    update = _validate_update({"values": {"at": "9:30", "to": None}}, schema, {})
    assert update == {"values": {"at": "09:30", "to": None}}


def test_declared_slots():
    payload = {
        "pages": [
            {
                "elements": [
                    {"kind": "body", "slot": "total"},
                    {"kind": "field", "name": "name"},
                    {"kind": "heading", "text": "x"},
                    {"kind": "image", "slot": "photo"},
                ]
            }
        ]
    }
    assert _declared_slots(payload) == {"total": "body", "photo": "image"}
    assert _declared_slots({}) == {}


_SLOTTED = {
    "pages": [
        {
            "elements": [
                {"kind": "heading", "slot": "title"},
                {"kind": "body", "slot": "total"},
                {"kind": "image", "slot": "photo"},
            ]
        }
    ]
}


@pytest.mark.parametrize(
    ("display", "message"),
    [
        ({"total": {"amount": 5}}, "display slot 'total' takes a string, number, boolean or null"),
        ({"title": ["a", "b"]}, "display slot 'title' takes a string, number, boolean or null"),
        ({"photo": 5}, "display slot 'photo' takes an image source string or null"),
        ({"total": float("nan")}, "display slot 'total' takes a finite number"),
        ({"total": float("inf")}, "display slot 'total' takes a finite number"),
        ({"total": float("-inf")}, "display slot 'total' takes a finite number"),
        ({"total": 10**400}, "display slot 'total' takes a finite number"),
    ],
)
def test_validate_update_display_refuses_a_value_its_slot_kind_does_not_take(display, message):
    with pytest.raises(FormReactionHandlerError, match=message):
        _validate_update_display(display, _SLOTTED)


@pytest.mark.parametrize(
    "display",
    [
        {"total": 12.5},
        {"total": 3},
        {"title": True},
        {"total": None},
        {"title": ""},
        {"photo": None},
        {"photo": "https://cdn.example.com/a.png"},
    ],
)
def test_validate_update_display_accepts_a_value_its_slot_kind_takes(display):
    _validate_update_display(display, _SLOTTED)


def test_normalize_event_page_and_submitted():
    from tai42_contract.interactions import FormReactions

    reactions = FormReactions(page_advanced=["Who"], submitted=True)
    assert _normalize_event({"kind": "page_advanced", "page": "Who"}, reactions) == {
        "kind": "page_advanced",
        "page": "Who",
    }
    assert _normalize_event({"kind": "submitted"}, reactions) == {"kind": "submitted"}
    with pytest.raises(FormReactionRequestError, match="not a declared page trigger"):
        _normalize_event({"kind": "page_advanced", "page": "Nope"}, reactions)
    with pytest.raises(FormReactionRequestError, match="invalid reaction event"):
        _normalize_event("nope", reactions)


def test_normalize_event_submitted_not_a_trigger():
    from tai42_contract.interactions import FormReactions

    with pytest.raises(FormReactionRequestError, match="submitted is not a declared"):
        _normalize_event({"kind": "submitted"}, FormReactions(field_changed=["name"]))


def test_validate_update_value_helpers_reject_malformed():
    with pytest.raises(FormReactionHandlerError, match="'values' must be an object"):
        _validate_update_values("x", _SCHEMA, {"name"})
    with pytest.raises(FormReactionHandlerError, match="not of the type of fields"):
        _validate_update_values({"n": "not-int"}, _SCHEMA, {"n"})
    with pytest.raises(FormReactionHandlerError, match="'options' must be an object"):
        _validate_update_options("x", _SCHEMA["properties"])
    with pytest.raises(FormReactionHandlerError, match="must be a non-empty list"):
        _validate_update_options({"slot": []}, _SCHEMA["properties"])
    with pytest.raises(FormReactionHandlerError, match="are malformed"):
        _validate_update_options({"slot": [{"nope": 1}]}, _SCHEMA["properties"])
    with pytest.raises(FormReactionHandlerError, match="'errors' must be an object"):
        _validate_update_errors("x", {"name"})
    with pytest.raises(FormReactionHandlerError, match="must be strings"):
        _validate_update_errors({"name": 5}, {"name"})
    with pytest.raises(FormReactionHandlerError, match="'display' must be an object"):
        _validate_update_display("x", {})


def test_validate_update_accepts_errors_and_options():
    update = {"errors": {"name": "too short"}, "options": {"slot": [{"value": "10am"}]}}
    assert _validate_update(update, _SCHEMA, {"schema": _SCHEMA}) == update


# --- enforce_submitted_check: the server-side submit gate every answer door runs ------
#
# The door calls this AFTER the schema check and BEFORE the record. It runs the form's
# ``submitted`` event through the one ``react`` chokepoint (NO prior react call) and refuses
# the answer when the handler returns per-field errors. These pin that it (a) runs the handler
# on a clean submit, (b) raises carrying the handler's errors on a decline, (c) is a no-op
# that never runs the handler when the form declares no ``submitted`` trigger, and (d) lets a
# handler raise surface loudly.


_SUBMITTED_REACTIONS = {"submitted": True, "choices": ["slot"]}


async def test_enforce_submitted_clean_runs_the_handler_and_passes(wired, monkeypatch):
    captured: dict = {}
    request = _reacting(wired.store, reactions=_SUBMITTED_REACTIONS)
    await wired.store.add(wired.fake, request, idle_ttl=86400)
    _stub_handler(monkeypatch, returns={}, captured=captured)
    assert await enforce_submitted_check("r1", AnswerFormat.FORM, request.format_payload, {"slot": "9am"}) is None
    # The handler RAN, on the submitted event, with the answer as its partial values.
    assert captured["event"] == {"kind": "submitted"}
    assert captured["values"] == {"slot": "9am"}


async def test_enforce_submitted_errors_raise_rejected(wired, monkeypatch):
    captured: dict = {}
    request = _reacting(wired.store, reactions=_SUBMITTED_REACTIONS)
    await wired.store.add(wired.fake, request, idle_ttl=86400)
    _stub_handler(monkeypatch, returns={"errors": {"slot": "bad"}}, captured=captured)
    with pytest.raises(SubmittedCheckRejectedError) as exc:
        await enforce_submitted_check("r1", AnswerFormat.FORM, request.format_payload, {"slot": "9am"})
    assert exc.value.errors == {"slot": "bad"}  # the per-field errors ride the raise for the door
    assert captured["event"] == {"kind": "submitted"}  # the handler RAN and DECLINED (did not raise)


async def test_enforce_submitted_without_the_trigger_is_a_noop(wired, monkeypatch):
    captured: dict = {}
    # A FORM whose reactions do NOT declare ``submitted``: the gate returns without running react.
    request = _reacting(wired.store, reactions={"field_changed": ["name"]})
    await wired.store.add(wired.fake, request, idle_ttl=86400)
    _stub_handler(monkeypatch, returns={"errors": {"slot": "bad"}}, captured=captured)
    assert await enforce_submitted_check("r1", AnswerFormat.FORM, request.format_payload, {"slot": "9am"}) is None
    # A FORM carrying NO reactions block at all is equally a no-op.
    assert await enforce_submitted_check("r1", AnswerFormat.FORM, {"schema": _SCHEMA}, {"slot": "9am"}) is None
    assert captured == {}  # the handler was never reached in either case


async def test_enforce_submitted_handler_raise_surfaces_loudly(wired, monkeypatch):
    request = _reacting(wired.store, reactions=_SUBMITTED_REACTIONS)
    await wired.store.add(wired.fake, request, idle_ttl=86400)

    async def _boom(**kwargs):
        raise FormReactionHandlerError("handler blew up")

    monkeypatch.setattr(reaction_module, "_run_reaction", _boom)
    with pytest.raises(FormReactionHandlerError, match="blew up"):
        await enforce_submitted_check("r1", AnswerFormat.FORM, request.format_payload, {"slot": "9am"})


_SHAPED_SCHEMA = {
    "type": "object",
    "properties": {
        "email": {"type": "string", "pattern": "^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", "format": "email"},
        "qty": {"type": "integer", "minimum": 1, "maximum": 9},
        "on": {"type": "string", "format": "date", "minDate": "2026-01-01"},
        "tags": {"type": "array", "items": {"type": "string", "minLength": 2}, "minItems": 2},
        "pick": {"type": "string", "enum": ["a", "b"]},
    },
    "required": ["email"],
}


async def test_a_partial_value_breaking_its_shape_still_reaches_the_handler(wired, monkeypatch):
    # The reaction type-checks partial values only; the shape is the surface's and the door's check.
    await wired.store.add(
        wired.fake,
        _reacting(wired.store, schema=_SHAPED_SCHEMA, reactions={"field_changed": ["pick"]}),
        idle_ttl=86400,
    )
    captured: dict = {}
    _stub_handler(monkeypatch, captured=captured)
    partial = {"email": "dhdhdh", "qty": 0, "on": "not-a-date", "tags": ["x"], "pick": "a"}
    assert await react("r1", {"kind": "field_changed", "field": "pick"}, partial, locale=None) == {}
    assert captured["values"] == partial


async def test_a_handler_value_breaking_its_shape_is_accepted_but_a_wrong_type_is_not(wired, monkeypatch):
    await wired.store.add(
        wired.fake,
        _reacting(wired.store, schema=_SHAPED_SCHEMA, reactions={"field_changed": ["pick"]}),
        idle_ttl=86400,
    )
    _stub_handler(monkeypatch, returns={"values": {"qty": 0, "email": "x"}})
    assert await react("r1", {"kind": "field_changed", "field": "pick"}, {}, locale=None) == {
        "values": {"qty": 0, "email": "x"}
    }
    _stub_handler(monkeypatch, returns={"values": {"qty": "many"}})
    with pytest.raises(FormReactionHandlerError, match="not of the type of fields"):
        await react("r1", {"kind": "field_changed", "field": "pick"}, {}, locale=None)


# --- what the log says of a refused update -------------------------------------------

_TYPED = "typed-by-a-person"
_SHUT_SCHEMA = {**_SCHEMA, "properties": {**_SCHEMA["properties"], "shut": False}}
_SLOT_PAGES = [
    {
        "title": "P",
        "elements": [
            {"kind": "heading", "slot": "title"},
            {"kind": "body", "slot": "total"},
            {"kind": "image", "slot": "photo"},
            *({"kind": "field", "name": name} for name in _SCHEMA["properties"]),
        ],
    }
]


@pytest.mark.parametrize(
    ("update", "misfit"),
    [
        pytest.param(_TYPED, "reaction handler must return a form update object", id="no object"),
        pytest.param({"nope": _TYPED}, "reaction update carries unknown keys ['nope']", id="unknown key"),
        pytest.param({"values": _TYPED}, "reaction update 'values' must be an object", id="values"),
        pytest.param(
            {"values": {"ghost": _TYPED}}, "reaction update values name undeclared fields ['ghost']", id="values: field"
        ),
        pytest.param(
            {"values": {"name": _TYPED, "tags": [_TYPED, 1], "n": _TYPED}},
            "reaction update values are not of the type of fields ['n', 'tags']",
            id="values: type",
        ),
        pytest.param(
            {"values": {"shut": _TYPED}},
            "reaction update values are not of the type of fields ['shut']",
            id="values: field that takes none",
        ),
        pytest.param({"options": _TYPED}, "reaction update 'options' must be an object", id="options"),
        pytest.param(
            {"options": {"name": [{"value": _TYPED}]}},
            "reaction update options for 'name' require a choice field: a string with a declared list or a choice "
            "control, or an array of strings",
            id="options: field",
        ),
        pytest.param(
            {"options": {"slot": _TYPED}},
            "reaction update options for 'slot' must be a non-empty list",
            id="options: no list",
        ),
        pytest.param(
            {"options": {"slot": [{"value": [_TYPED], "label": " "}]}},
            "reaction update options for 'slot' are malformed: value: string_type; label: value_error",
            id="options: malformed",
        ),
        pytest.param(
            {"options": {"slot": [{"value": _TYPED}]}},
            "reaction update options add choices the form was not sent with "
            "to fields not named in reactions.choices: ['slot']",
            id="options: unsent",
        ),
        pytest.param({"errors": _TYPED}, "reaction update 'errors' must be an object", id="errors"),
        pytest.param(
            {"errors": {"ghost": _TYPED}}, "reaction update errors name undeclared fields ['ghost']", id="errors: field"
        ),
        pytest.param(
            {"errors": {"name": [_TYPED], "n": _TYPED}},
            "reaction update error messages must be strings: ['name']",
            id="errors: type",
        ),
        pytest.param({"display": _TYPED}, "reaction update 'display' must be an object", id="display"),
        pytest.param(
            {"display": {"ghost": _TYPED}},
            "reaction update display names undeclared slots ['ghost']",
            id="display: slot",
        ),
        pytest.param(
            {"display": {"total": [_TYPED]}},
            "reaction update display slot 'total' takes a string, number, boolean or null",
            id="display: text",
        ),
        pytest.param(
            {"display": {"photo": {"src": _TYPED}}},
            "reaction update display slot 'photo' takes an image source string or null",
            id="display: image",
        ),
        pytest.param(
            {"display": {"title": _TYPED, "total": 10**400}},
            "reaction update display slot 'total' takes a finite number",
            id="display: number",
        ),
    ],
)
async def test_a_refused_update_says_in_its_error_and_the_log_what_did_not_fit_and_no_value(
    wired, monkeypatch, caplog, update, misfit
):
    request = _reacting(wired.store, reactions={"field_changed": ["name"]}, schema=_SHUT_SCHEMA, pages=_SLOT_PAGES)
    await wired.store.add(wired.fake, request, idle_ttl=86400)
    _stub_handler(monkeypatch, returns=update)

    with pytest.raises(FormReactionHandlerError) as refused:
        await react("r1", {"kind": "field_changed", "field": "name"}, {"name": _TYPED}, locale=None)

    assert str(refused.value) == misfit
    shown = "".join(traceback.format_exception(refused.value))
    assert shown.endswith(f": {misfit}\n")
    assert _TYPED not in shown
    assert shown.count("Traceback") == 1
    assert [(record.getMessage(), record.exc_info) for record in caplog.records if record.levelname == "ERROR"] == [
        (f"reaction handler 'react_tool' for interaction r1 failed: invalid_update: {misfit}", None)
    ]
    assert _TYPED not in caplog.text


def test_types_only_schema_keeps_only_the_types():
    out = _types_only_schema(_SHAPED_SCHEMA)
    assert out["properties"] == {
        "email": {"type": "string"},
        "qty": {"type": "integer"},
        "on": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "pick": {"type": "string"},
    }


async def test_an_answer_with_a_field_the_form_does_not_declare_reaches_the_submit_check(wired, monkeypatch):
    captured: dict = {}
    request = _reacting(wired.store, reactions=_SUBMITTED_REACTIONS)
    await wired.store.add(wired.fake, request, idle_ttl=86400)
    _stub_handler(monkeypatch, returns={}, captured=captured)
    answer = {"slot": "9am", "note": "late"}
    assert await enforce_submitted_check("r1", AnswerFormat.FORM, request.format_payload, answer) is None
    assert captured["values"] == answer
    # Mid-form, a value names a declared field alone.
    with pytest.raises(FormReactionRequestError, match="note"):
        await react("r1", {"kind": "submitted"}, answer, locale=None)


async def test_the_types_of_a_form_are_judged_by_the_version_it_names(wired, monkeypatch):
    # ``any`` is a type of draft-03 alone.
    schema = {
        "$schema": "http://json-schema.org/draft-03/schema#",
        "type": "object",
        "properties": {**_SCHEMA["properties"], "extra": {"type": "any"}},
    }
    request = _reacting(wired.store, schema=schema, reactions=_SUBMITTED_REACTIONS)
    await wired.store.add(wired.fake, request, idle_ttl=86400)
    _stub_handler(monkeypatch, returns={"values": {"extra": 1}})
    answer = {"slot": "9am", "extra": [1]}
    assert await enforce_submitted_check("r1", AnswerFormat.FORM, request.format_payload, answer) is None


# --- a form refused at Submit is announced ----------------------------------------------


_CODE_FORM = {"type": "object", "properties": {"code": {"type": "string", "title": "Code"}}}
_EVERY_TRIGGER = {"field_changed": ["code"], "page_advanced": ["one"], "submitted": True}
_CODE_REFUSED = {"errors": {"code": "no such code"}}


@pytest.fixture
def announced(monkeypatch) -> list[tuple[Any, ...]]:
    """Every refused reply announced: the question, the reply, its refusal and what rode beside it."""
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        manual_inbound,
        "announce_refused_reply",
        lambda interaction_id, reply, refusal, **beside: calls.append((interaction_id, reply, refusal, beside)),
    )
    return calls


async def _open_code_form(wired) -> None:
    form = _reacting(
        wired.store,
        schema=_CODE_FORM,
        reactions=_EVERY_TRIGGER,
        pages=[{"title": "one", "elements": [{"kind": "field", "name": "code"}]}],
    )
    await wired.store.add(wired.fake, form, idle_ttl=86400)


async def test_a_submitted_check_that_refuses_announces_the_refused_form(wired, monkeypatch, announced):
    await _open_code_form(wired)
    _stub_handler(monkeypatch, returns=_CODE_REFUSED)

    update = await react("r1", SubmittedEvent(), {"code": "A-1"}, locale=None)

    assert update == _CODE_REFUSED
    refusal = AnswerClaim(AnswerClaimOutcome.REFUSED, reason="Code: no such code", errors={"code": "no such code"})
    beside = {"params": None, "medium_message_id": None, "reply_to_medium_message_id": None}
    assert announced == [("r1", {"code": "A-1"}, refusal, beside)]


@pytest.mark.parametrize(
    "event", [{"kind": "field_changed", "field": "code"}, {"kind": "page_advanced", "page": "one"}]
)
async def test_a_field_change_and_a_page_advance_announce_nothing(event, wired, monkeypatch, announced):
    await _open_code_form(wired)
    _stub_handler(monkeypatch, returns=_CODE_REFUSED)

    assert await react("r1", event, {"code": "A-1"}, locale=None) == _CODE_REFUSED

    assert announced == []


async def test_a_submit_checked_clean_announces_nothing(wired, monkeypatch, announced):
    await _open_code_form(wired)
    _stub_handler(monkeypatch)

    assert await react("r1", SubmittedEvent(), {"code": "A-1"}, locale=None) == {}

    assert announced == []


async def test_an_answer_door_s_submit_check_announces_nothing(wired, monkeypatch, announced):
    await _open_code_form(wired)
    _stub_handler(monkeypatch, returns=_CODE_REFUSED)
    payload = {"schema": _CODE_FORM, "reactions": _EVERY_TRIGGER}

    with pytest.raises(SubmittedCheckRejectedError):
        await enforce_submitted_check("r1", AnswerFormat.FORM, payload, {"code": "A-1"})

    assert announced == []


async def test_a_submit_by_no_participant_announces_nothing(wired, monkeypatch, announced):
    await _open_code_form(wired)
    _stub_handler(monkeypatch, returns=_CODE_REFUSED)

    assert await react("r1", SubmittedEvent(), {"code": "A-1"}, locale=None, announce_refusal=False) == _CODE_REFUSED

    assert announced == []


async def test_a_submitted_check_that_fails_or_finds_the_form_closed_announces_nothing(wired, monkeypatch, announced):
    await _open_code_form(wired)
    _stub_handler(monkeypatch, returns={"errors": {"undeclared": "no"}})

    with pytest.raises(FormReactionHandlerError):
        await react("r1", SubmittedEvent(), {"code": "A-1"}, locale=None)
    with pytest.raises(FormReactionClosedError):
        await react("gone", SubmittedEvent(), {"code": "A-1"}, locale=None)

    assert announced == []
