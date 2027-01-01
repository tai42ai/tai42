"""The two mid-form reaction routes — the unauthenticated callback sibling (under the
ticket) and the authenticated in-app sibling (under the answer door's correlation) — both route
every reaction through the ONE ``react`` chokepoint with the caps/correlation of the answer
route each is a sibling of, adding nothing."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from tai42_contract.interactions import (
    AnswerFormat,
    FieldChangedEvent,
    FormReactionHandlerError,
    InteractionRequest,
    InteractionResponse,
)

from tai42_skeleton.app.channels_facet import ChannelsFacet
from tai42_skeleton.app.facets.interactions import InteractionsFacet
from tai42_skeleton.conversations import manual_inbound
from tai42_skeleton.interactions import callback_claim, continuation_frame, reaction_failed
from tai42_skeleton.interactions import reaction as reaction_module
from tai42_skeleton.operations import interactions as ops
from tai42_skeleton.operations.errors import ConflictError, ForbiddenError, UpstreamError
from tai42_skeleton.routers import interactions as router

from ..._http_responses import response_data, response_error, response_json
from ...interactions._continuation_support import bind_no_identity
from ._harness import _identity, _seed_reacting_form, make_request


def _reacting_req(
    store, *, iid="r1", gid="rg", audience=None, reaction_tool: str | None = "react_tool"
) -> InteractionRequest:
    now = datetime.now(UTC)
    future = now + timedelta(hours=1)
    payload: dict = {"schema": {"type": "object", "properties": {"name": {"type": "string"}}}}
    overrides: dict = {}
    if reaction_tool is not None:
        payload["reactions"] = {"field_changed": ["name"], "submitted": True}
        overrides = {
            "mode": "async",
            "continuation_tool": "resume",
            "continuation_identity": "svc-key",
            "expiry_at": future,
            "reaction_tool": reaction_tool,
        }
    return InteractionRequest(
        interaction_id=iid,
        group_id=gid,
        question="Fill?",
        answer_format=AnswerFormat.FORM,
        format_payload=payload,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=future,
        audience=audience,
        audience_kind=None if audience is None else "human",
        **overrides,
    )


def _wire_reaction(wired, fake_client_ctx, *, run=None, raises=None):
    for module in (reaction_module, reaction_failed):
        wired.monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        wired.monkeypatch.setattr(module, "interactions_settings", lambda: wired.settings)

    async def _run(**kwargs):
        if raises is not None:
            raise raises
        return {"values": {"name": "Al"}} if run is None else run

    wired.monkeypatch.setattr(reaction_module, "_run_reaction", _run)


def _body(event, values) -> bytes:
    return json.dumps({"event": event, "values": values}).encode()


# === the unauthenticated channel-callback reaction route ====================


async def test_callback_react_runs_the_chokepoint(wired, fake_client_ctx):
    _wire_reaction(wired, fake_client_ctx)
    await wired.store.add(wired.fake, _reacting_req(wired.store), idle_ttl=86400, ticket="TKT", ticket_ttl=60)
    body = _body({"kind": "field_changed", "field": "name"}, {"name": "x"})
    resp = await router.callback_react(make_request("POST", path_params={"ticket": "TKT"}, body=body))
    assert resp.status_code == 200
    assert response_data(resp)["update"] == {"values": {"name": "Al"}}


async def test_callback_react_unknown_ticket_is_404(wired, fake_client_ctx):
    _wire_reaction(wired, fake_client_ctx)
    resp = await router.callback_react(
        make_request("POST", path_params={"ticket": "NOPE"}, body=_body({"kind": "submitted"}, {}))
    )
    assert resp.status_code == 404


async def test_callback_react_bad_body_is_400(wired, fake_client_ctx):
    _wire_reaction(wired, fake_client_ctx)
    await wired.store.add(wired.fake, _reacting_req(wired.store), idle_ttl=86400, ticket="TKT", ticket_ttl=60)
    resp = await router.callback_react(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"values": {}}'))
    assert resp.status_code == 400


async def test_callback_react_on_static_form_is_409(wired, fake_client_ctx):
    _wire_reaction(wired, fake_client_ctx)
    await wired.store.add(
        wired.fake, _reacting_req(wired.store, reaction_tool=None), idle_ttl=86400, ticket="TKT", ticket_ttl=60
    )
    resp = await router.callback_react(
        make_request("POST", path_params={"ticket": "TKT"}, body=_body({"kind": "submitted"}, {}))
    )
    assert resp.status_code == 409


async def test_callback_react_handler_error_is_502(wired, fake_client_ctx):
    _wire_reaction(wired, fake_client_ctx, raises=FormReactionHandlerError("boom"))
    await wired.store.add(wired.fake, _reacting_req(wired.store), idle_ttl=86400, ticket="TKT", ticket_ttl=60)
    body = _body({"kind": "field_changed", "field": "name"}, {"name": "x"})
    resp = await router.callback_react(make_request("POST", path_params={"ticket": "TKT"}, body=body))
    assert resp.status_code == 502
    assert response_error(resp) == "Sorry, this form could not be updated right now. Please try again."


async def test_callback_react_an_event_outside_the_contract_vocabulary_is_400(wired, fake_client_ctx):
    _wire_reaction(wired, fake_client_ctx)
    await wired.store.add(wired.fake, _reacting_req(wired.store), idle_ttl=86400, ticket="TKT", ticket_ttl=60)
    for event in ({"kind": "wiggled"}, {"kind": "field_changed", "field": "name", "extra": 1}):
        resp = await router.callback_react(
            make_request("POST", path_params={"ticket": "TKT"}, body=_body(event, {"name": "x"}))
        )
        assert resp.status_code == 400
        assert "invalid reaction event" in response_error(resp)


async def test_callback_react_names_every_refused_field_of_the_event(wired, fake_client_ctx):
    _wire_reaction(wired, fake_client_ctx)
    await wired.store.add(wired.fake, _reacting_req(wired.store), idle_ttl=86400, ticket="TKT", ticket_ttl=60)
    event = {"kind": "field_changed", "field": 5, "x": 1}
    resp = await router.callback_react(
        make_request("POST", path_params={"ticket": "TKT"}, body=_body(event, {"name": "x"}))
    )
    assert resp.status_code == 400
    assert response_error(resp) == (
        "invalid reaction event: field: Input should be a valid string; Extra inputs are not permitted"
    )


# === the authenticated in-app reaction operation ============================


async def test_react_operation_runs_the_chokepoint(wired, fake_client_ctx):
    _wire_reaction(wired, fake_client_ctx)
    await wired.store.add(wired.fake, _reacting_req(wired.store), idle_ttl=86400)
    result = await ops.react_interaction("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"})
    assert result == {"interaction_id": "r1", "update": {"values": {"name": "Al"}}}


async def test_react_operation_on_static_form_conflicts(wired, fake_client_ctx):
    _wire_reaction(wired, fake_client_ctx)
    await wired.store.add(wired.fake, _reacting_req(wired.store, reaction_tool=None), idle_ttl=86400)
    with pytest.raises(ConflictError):
        await ops.react_interaction("r1", {"kind": "submitted"}, {})


async def test_react_operation_honours_the_audience_gate(wired, fake_client_ctx):
    _wire_reaction(wired, fake_client_ctx)
    await wired.store.add(wired.fake, _reacting_req(wired.store, audience="alice"), idle_ttl=86400)
    # A restricted caller that is not the addressed identity is refused — the answer door's gate.
    with _identity(user_id="bob", owner="acme"), pytest.raises(ForbiddenError):
        await ops.react_interaction("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"})


async def test_react_operation_handler_error_is_upstream(wired, fake_client_ctx):
    _wire_reaction(wired, fake_client_ctx, raises=FormReactionHandlerError("boom"))
    await wired.store.add(wired.fake, _reacting_req(wired.store), idle_ttl=86400)
    with pytest.raises(UpstreamError):
        await ops.react_interaction("r1", {"kind": "field_changed", "field": "name"}, {"name": "x"})


# === a form refused at Submit ===============================================


@pytest.fixture
def announced(monkeypatch) -> list[tuple[str, dict]]:
    """Every refused reply announced: its question and the reply."""
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        manual_inbound, "announce_refused_reply", lambda asked, reply, _refusal, **_beside: calls.append((asked, reply))
    )
    return calls


async def test_callback_react_announces_a_refused_submit(wired, fake_client_ctx, announced):
    _wire_reaction(wired, fake_client_ctx, run={"errors": {"name": "taken"}})
    await wired.store.add(wired.fake, _reacting_req(wired.store), idle_ttl=86400, ticket="TKT", ticket_ttl=60)

    resp = await router.callback_react(
        make_request("POST", path_params={"ticket": "TKT"}, body=_body({"kind": "submitted"}, {"name": "x"}))
    )

    assert response_data(resp)["update"] == {"errors": {"name": "taken"}}
    assert announced == [("r1", {"name": "x"})]


async def test_react_operation_announces_no_refused_submit(wired, fake_client_ctx, announced):
    _wire_reaction(wired, fake_client_ctx, run={"errors": {"name": "taken"}})
    await wired.store.add(wired.fake, _reacting_req(wired.store), idle_ttl=86400)

    result = await ops.react_interaction("r1", {"kind": "submitted"}, {"name": "x"})

    assert result["update"] == {"errors": {"name": "taken"}}
    assert announced == []


# === what every reaction door leaves in the log ==============================

_CHANGED = {"kind": "field_changed", "field": "name"}
_TYPED = "typed-by-a-person"


async def _through_the_callback_door() -> None:
    body = _body(_CHANGED, {"name": _TYPED})
    resp = await router.callback_react(make_request("POST", path_params={"ticket": "TKT"}, body=body))
    assert resp.status_code == 502


async def _through_the_in_app_door() -> None:
    with pytest.raises(UpstreamError):
        await ops.react_interaction("r1", _CHANGED, {"name": _TYPED})


async def _through_the_channels_facet() -> None:
    url = "https://cb.example/api/interactions/callback/TKT"
    claim = await ChannelsFacet(MagicMock()).react(url, _CHANGED, {"name": _TYPED}, locale=None)
    assert claim.failed is not None


async def _through_the_interactions_facet() -> None:
    with pytest.raises(FormReactionHandlerError):
        await InteractionsFacet(MagicMock()).react("r1", FieldChangedEvent(field="name"), {"name": _TYPED})


_every_door = pytest.mark.parametrize(
    "react_through",
    [
        _through_the_callback_door,
        _through_the_in_app_door,
        _through_the_channels_facet,
        _through_the_interactions_facet,
    ],
)


@_every_door
async def test_an_invalid_update_is_logged_once_in_the_same_words_at_every_door(
    wired, fake_client_ctx, caplog, react_through
):
    _wire_reaction(wired, fake_client_ctx, run={"values": {"name": [_TYPED]}})
    await wired.store.add(wired.fake, _reacting_req(wired.store), idle_ttl=86400, ticket="TKT", ticket_ttl=60)

    await react_through()

    assert [(record.getMessage(), record.exc_info) for record in caplog.records if record.levelname == "ERROR"] == [
        (
            "reaction handler 'react_tool' for interaction r1 failed: invalid_update: "
            "reaction update values are not of the type of fields ['name']",
            None,
        )
    ]
    assert _TYPED not in caplog.text


@_every_door
async def test_a_handler_that_raises_is_logged_once_at_every_door(wired, fake_client_ctx, caplog, react_through):
    async def raises(*_args, **_kwargs):
        raise RuntimeError("boom")

    run_reaction = reaction_module._run_reaction
    _wire_reaction(wired, fake_client_ctx)
    wired.monkeypatch.setattr(reaction_module, "_run_reaction", run_reaction)
    wired.monkeypatch.setattr(continuation_frame, "bind_execution_identity", bind_no_identity)
    tools = SimpleNamespace(tools=SimpleNamespace(run_tool=raises))
    wired.monkeypatch.setattr(reaction_module, "tai42_app", tools)
    await wired.store.add(wired.fake, _reacting_req(wired.store), idle_ttl=86400, ticket="TKT", ticket_ttl=60)

    await react_through()

    [record] = [record for record in caplog.records if record.levelname == "ERROR"]
    assert record.getMessage() == "reaction handler 'react_tool' for interaction r1 failed"
    assert record.exc_info is not None


# === the server-side submitted check on the callback answer door ====
#
# The callback answer door runs the form's
# ``submitted`` handler, after the schema check and before the record, via
# ``enforce_submitted_check``. The answer is POSTed DIRECTLY under the ticket with NO prior
# reaction call; a handler returning per-field errors refuses the answer as a 400 carrying
# ``errors`` + ``retry_in_place`` (the form stays pending), while a clean handler records it.

_SUBMITTED_SCHEMA = {"type": "object", "properties": {"slot": {"type": "string", "enum": ["9am", "10am"]}}}
_SUBMITTED_REACTIONS = {"submitted": True, "choices": ["slot"]}


def _wire_submitted(wired, fake_client_ctx, *, returns, captured) -> None:
    # The door reaches ``enforce_submitted_check`` -> ``react`` -> ``_run_reaction`` through the
    # reaction module's own seams: point its store at the same fake and stub the handler run.
    for module in (reaction_module, reaction_failed):
        wired.monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        wired.monkeypatch.setattr(module, "interactions_settings", lambda: wired.settings)

    async def _run(**kwargs):
        captured.update(kwargs)
        return returns

    wired.monkeypatch.setattr(reaction_module, "_run_reaction", _run)


async def test_callback_answer_submitted_rejection_refuses_and_keeps_pending(wired, fake_client_ctx):
    captured: dict = {}
    _wire_submitted(wired, fake_client_ctx, returns={"errors": {"slot": "taken"}}, captured=captured)
    await _seed_reacting_form(wired, schema=_SUBMITTED_SCHEMA, reactions=_SUBMITTED_REACTIONS)
    body = json.dumps({"answer": {"slot": "9am"}}).encode()
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=body))
    assert resp.status_code == 400
    payload = response_json(resp)
    assert payload["errors"] == {"slot": "taken"}  # the handler's per-field errors ride the refusal
    assert payload["retry_in_place"] is True
    assert captured["event"] == {"kind": "submitted"}  # the server RAN the submit check with the answer
    assert captured["values"] == {"slot": "9am"}
    # Refused: the form stays pending. If the enforcement were removed the answer would record and
    # the door would answer 200 "answered" — these assertions would fail.
    state = await wired.store.get_state(wired.fake, "i1")
    assert state is not None
    assert state.status == "pending"
    assert state.response is None


async def test_callback_answer_submitted_clean_records_the_answer(wired, fake_client_ctx):
    # The clean submit check lets the answer record; the detached continuation fire a claimed
    # async park schedules is a separate concern, stubbed to a no-op here.
    async def _noop_fire(*args, **kwargs):
        return None

    wired.monkeypatch.setattr(ops, "fire_continuation_after_claim", _noop_fire)
    captured: dict = {}
    _wire_submitted(wired, fake_client_ctx, returns={}, captured=captured)
    await _seed_reacting_form(wired, schema=_SUBMITTED_SCHEMA, reactions=_SUBMITTED_REACTIONS)
    body = json.dumps({"answer": {"slot": "9am"}}).encode()
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=body))
    assert resp.status_code == 200
    assert response_data(resp)["status"] == "answered"
    assert captured["event"] == {"kind": "submitted"}  # the server RAN the submit check here too
    state = await wired.store.get_state(wired.fake, "i1")
    assert state is not None
    assert state.status == "answered"
    assert state.response is not None
    assert state.response.answer == {"slot": "9am"}


async def _end_before_the_submit_check(wired, fake_client_ctx, end) -> None:
    """Run the door's submit check only after ``end`` resolved the form: the race between its read and its check."""
    _wire_submitted(wired, fake_client_ctx, returns={}, captured={})
    real_check = callback_claim.enforce_submitted_check

    async def _check(interaction_id, *args):
        await end(interaction_id)
        await real_check(interaction_id, *args)

    wired.monkeypatch.setattr(callback_claim, "enforce_submitted_check", _check)


async def test_callback_answer_whose_form_was_answered_before_its_submit_check_is_already_answered(
    wired, fake_client_ctx
):
    async def _answered(interaction_id: str) -> None:
        response = InteractionResponse(
            interaction_id=interaction_id, answer={"slot": "10am"}, answered_by="t", answered_at=datetime.now(UTC)
        )
        assert await wired.store.record_answer(
            wired.fake,
            response,
            "g1",
            reply_ttl=60,
            continuation_horizon=60,
            continuation_first_attempt_at_ms=int(datetime.now(UTC).timestamp() * 1000) + 3_600_000,
        )

    await _end_before_the_submit_check(wired, fake_client_ctx, _answered)
    await _seed_reacting_form(wired, schema=_SUBMITTED_SCHEMA, reactions=_SUBMITTED_REACTIONS)
    body = json.dumps({"answer": {"slot": "9am"}}).encode()

    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=body))

    # Someone else's answer won.
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"status": "already_answered"}}


async def test_callback_answer_whose_form_was_withdrawn_before_its_submit_check_is_the_withdrawn_refusal(
    wired, fake_client_ctx
):
    async def _withdrawn(interaction_id: str) -> None:
        response = InteractionResponse(
            interaction_id=interaction_id, answer=None, answered_by="t", answered_at=datetime.now(UTC)
        )
        assert await wired.store.record_withdrawal(wired.fake, response, "g1", cause="cancelled")

    await _end_before_the_submit_check(wired, fake_client_ctx, _withdrawn)
    await _seed_reacting_form(wired, schema=_SUBMITTED_SCHEMA, reactions=_SUBMITTED_REACTIONS)
    body = json.dumps({"answer": {"slot": "9am"}}).encode()

    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=body))

    assert resp.status_code == 409
    assert response_json(resp) == {"error": "This question is no longer available."}
