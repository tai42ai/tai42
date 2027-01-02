"""Interactions callback doors: the POST data claim, the GET redirect/confirm/reply pages,
webhook-verifier binding, channel-delivered typed formats, and the store-unconfigured OFF gate."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tai42_contract.conversations import channel_door
from tai42_contract.interactions import (
    EXPIRY_ANSWER,
    AnswerFormat,
    AnswerMismatchPolicy,
    AskAnswer,
    InteractionRequest,
    InteractionResponse,
)
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.conversations import mode_store as mode_store_module
from tai42_skeleton.conversations import target_config as target_config_module
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.send_models import AskReply, AskSend
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.hooks import manager_reach
from tai42_skeleton.interactions import callback_claim
from tai42_skeleton.interactions.caller_ask import CALLER_ASK_RESOLUTION_REFUSED
from tai42_skeleton.interactions.continuation_dispatch import EXPIRY_ANSWERED_BY
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations.interactions import pending_frame
from tai42_skeleton.routers import interactions as router
from tai42_skeleton.routers.interactions.callback import _POST_ONLY_EMPTY_BODY_DENY
from tai42_skeleton.routers.interactions.callback_envelope import callback_post_size_guard
from tai42_skeleton.routers.interactions.pages import _render_awaiting_page, _render_confirm_page

from ..._fakes.hooks_manager import ManualInboundHooks
from ..._fakes.webhook_verifier import RecordingVerifier
from ..._http_responses import response_data, response_error, response_json
from ..._interaction_doors import wire_door_settings
from ..._interactions_store import await_add_event
from ...conversations.conftest import _channel_route, announcements_ended, serve_routes, serve_stores
from ._harness import (
    _BINDING,
    _answer_bound,
    _caller_ask_request,
    _external_request,
    _off,
    _plain_request,
    _seed,
    _seed_form,
    _seed_form_payload,
    _seed_typed,
    _typed_request,
    make_request,
)


async def test_post_caller_ask_typed_refused_409(wired):
    # A caller ask reaching the public answer route through a ticket (defence-in-depth:
    # a caller ask carries no ticket) is refused loudly before the typed claim branch —
    # it is answerable only by its calling run.
    await wired.store.add(
        wired.fake, _caller_ask_request(wired.store, fmt=AnswerFormat.TEXT), idle_ttl=86400, ticket="TKT", ticket_ttl=60
    )
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "x"}'))
    assert resp.status_code == 409
    assert response_error(resp) == CALLER_ASK_RESOLUTION_REFUSED


async def test_post_caller_ask_external_refused_409(wired):
    # The same refusal pre-empts the external claim branch: the shared seam runs before
    # the door splits on answer_format, so an EXTERNAL-format caller ask is refused too.
    await wired.store.add(
        wired.fake,
        _caller_ask_request(wired.store, fmt=AnswerFormat.EXTERNAL, payload={"url": "https://ext.example/r"}),
        idle_ttl=86400,
        ticket="TKT",
        ticket_ttl=60,
    )
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"approved": true}'))
    assert resp.status_code == 409
    assert response_error(resp) == CALLER_ASK_RESOLUTION_REFUSED


async def test_post_valid_body_wakes_caller(wired):
    task = asyncio.create_task(ask("Sign?", answer_format="external", link="{callback_url}", timeout=WAIT_TIMEOUT_S))
    iid, _gid = await await_add_event(wired.fake, wired.store)

    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"signed":true}'))
    assert resp.status_code == 200
    assert response_data(resp)["status"] == "answered"

    result = await task
    assert result == AskAnswer(answer={"signed": True}, reply_to=None, params=None)
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.response is not None
    assert state.response.answered_by == "system:external-callback"


async def test_post_to_a_waiting_ask_leaves_the_channel_s_settle_to_that_ask(wired):
    request = _external_request(wired.store).model_copy(update={"channel": "neutral", "recipient": "r1"})
    await wired.store.add(wired.fake, request, idle_ttl=86400, ticket="TKT", ticket_ttl=60)
    await wired.store.mark_delivery_over(wired.fake, "i1", int(request.timeout_at.timestamp() * 1000))

    first = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"signed":true}'))
    second = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"signed":true}'))

    assert response_data(first)["status"] == "answered"
    assert response_data(second)["status"] == "already_answered"
    assert wired.settles == []
    owed = await wired.store.read_settle_due(wired.fake, "i1")
    assert owed is not None
    assert owed.end == "answered"


async def test_post_form_answer_schema_mismatch_400_carries_field(wired):
    # The callback door's form-answer 400 body carries the platform's plain sentence for the
    # failing field and its name as an optional ``field`` key, so a page can pin the
    # sentence on the right control.
    schema = {"type": "object", "properties": {"count": {"type": "integer"}}}
    await _seed_form(wired, schema=schema)
    resp = await router.callback(
        make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": {"count": "abc"}}')
    )
    assert resp.status_code == 400
    body = response_json(resp)
    assert body["error"] == "Enter a whole number"
    assert body["field"] == "count"
    # The door signals a correlated channel that this rejection is re-answerable in
    # place — the live ask stands, so the participant can answer again.
    assert body["retry_in_place"] is True


@pytest.mark.parametrize(("words", "row"), [({"no_items": "None"}, "Item 2"), ({"item_label": "Entry {n}"}, "Entry 2")])
async def test_post_form_answer_refused_in_a_list_names_the_row(wired, words, row):
    names = {"type": "array", "items": {"type": "string", "maxLength": 3}}
    payload = {"schema": {"type": "object", "properties": {"names": names}}}
    await _seed_form_payload(wired, format_payload={**payload, "wording": {"form": {"fields": {"names": words}}}})
    body = b'{"answer": {"names": ["a", "long"]}}'
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=body))
    assert resp.status_code == 400
    assert response_json(resp)["error"] == f"{row}: Enter at most 3 characters"
    assert response_json(resp)["field"] == "names"


async def test_post_form_answer_reads_a_clock_time_in_the_questions_zone(wired):
    schema = {"type": "object", "properties": {"at": {"type": "string", "format": "date-time"}}}
    await _seed_form(wired, schema=schema, time_zone="Europe/Paris")
    resp = await router.callback(
        make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": {"at": "2026-07-15T09:30"}}')
    )
    assert resp.status_code == 200
    state = await wired.store.get_state(wired.fake, "i1")
    assert state.response.answer == {"at": "2026-07-15T09:30:00+02:00"}


async def test_post_form_answer_missing_required_field_400_names_the_field(wired):
    schema = {"type": "object", "required": ["count"], "properties": {"count": {"type": "integer"}}}
    await _seed_form(wired, schema=schema)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": {}}'))
    assert resp.status_code == 400
    body = response_json(resp)
    assert body["error"] == "This field is required"
    assert body["field"] == "count"
    assert body["retry_in_place"] is True


async def test_post_form_answer_root_mismatch_400_omits_field(wired):
    # A fault on the answer object itself (an undeclared key under ``additionalProperties: false``)
    # has no answer-field location, so the 400 body carries NO ``field`` key.
    schema = {"type": "object", "additionalProperties": False, "properties": {"count": {"type": "integer"}}}
    await _seed_form(wired, schema=schema)
    resp = await router.callback(
        make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": {"count": 1, "extra": 2}}')
    )
    assert resp.status_code == 400
    body = response_json(resp)
    assert (
        body["error"] == "answer does not match schema: Additional properties are not allowed ('extra' was unexpected)"
    )
    assert "field" not in body
    # The retry-in-place policy signal is present even when the failing field is
    # unlocated (no ``field`` key).
    assert body["retry_in_place"] is True


async def test_post_unknown_ticket_404(wired):
    resp = await router.callback(make_request("POST", path_params={"ticket": "NOPE"}, body=b"{}"))
    assert resp.status_code == 404
    assert response_json(resp) == {"error": "not found"}
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"


async def test_post_expired_ticket_404_identical(wired):
    await _seed(wired, budget=60)
    wired.fake.advance(61)  # ticket TTL elapsed
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b"{}"))
    assert resp.status_code == 404
    assert response_json(resp) == {"error": "not found"}


async def test_post_state_missing_after_resolve_404(wired):
    await _seed(wired)
    # A cancel/timeout prune deletes state while the ticket lives out its TTL.
    await wired.store.prune_pending(wired.fake, "i1", "g1")
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b"{}"))
    assert resp.status_code == 404
    assert response_json(resp) == {"error": "not found"}


async def test_post_answered_idempotent_200_and_ticket_survives(wired):
    await _seed(wired)
    prior = InteractionResponse(
        interaction_id="i1", answer={"x": 1}, answered_by="system:external-callback", answered_at=datetime.now(UTC)
    )
    await wired.store.record_answer(wired.fake, prior, "g1", reply_ttl=60, ticket="TKT", ticket_ttl=86400)

    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"y":2}'))
    assert resp.status_code == 200
    assert response_data(resp)["status"] == "already_answered"
    # The ticket still resolves (never deleted).
    assert await wired.store.resolve_ticket(wired.fake, "TKT") == "i1"


async def test_an_external_answer_keeps_a_quoted_id_key_as_payload_and_quotes_nothing(wired):
    # An external answer is the verbatim body: a ``reply_to_medium_message_id`` key in it is the
    # payload's own data, never the medium's quoted-message id.
    await _seed(wired)
    body = {"approved": True, "reply_to_medium_message_id": "mid-9"}
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=json.dumps(body).encode()))
    assert resp.status_code == 200
    state = await wired.store.get_state(wired.fake, "i1")
    assert state is not None
    assert state.response is not None
    assert state.response.answer == body
    assert state.response.reply_to_medium_message_id is None


@pytest.mark.parametrize("body", [b"[1,2]", b'"scalar"', b"not json at all"])
async def test_post_non_object_body_400(wired, body):
    await _seed(wired)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=body))
    assert resp.status_code == 400
    # Caller stays blocked: the interaction is still pending.
    state = await wired.store.get_state(wired.fake, "i1")
    assert state is not None
    assert state.status == "pending"


async def test_post_schema_invalid_then_valid(wired):
    schema = {"type": "object", "required": ["x"], "properties": {"x": {"type": "integer"}}}
    task = asyncio.create_task(
        ask("Sign?", answer_format="external", link="{callback_url}", schema=schema, timeout=WAIT_TIMEOUT_S)
    )
    await await_add_event(wired.fake, wired.store)

    bad = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"nope":1}'))
    assert bad.status_code == 400
    assert not task.done()

    good = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"x":7}'))
    assert good.status_code == 200
    assert await task == AskAnswer(answer={"x": 7}, reply_to=None, params=None)


async def test_post_oversized_body_413(wired):
    wired.settings.callback_max_body_bytes = 10
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b"x" * 100))
    assert resp.status_code == 413


async def test_post_oversized_query_413(wired):
    wired.settings.callback_max_body_bytes = 10
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, query="a=" + "z" * 100))
    assert resp.status_code == 413


async def test_post_large_body_small_content_length_413(wired):
    wired.settings.callback_max_body_bytes = 10
    # A lying/absent Content-Length must not bypass the ACTUAL-byte cap.
    resp = await router.callback(
        make_request("POST", path_params={"ticket": "TKT"}, body=b"x" * 100, headers={"content-length": "2"})
    )
    assert resp.status_code == 413


async def test_post_empty_body_uses_query_params(wired):
    task = asyncio.create_task(ask("Sign?", answer_format="external", link="{callback_url}", timeout=WAIT_TIMEOUT_S))
    await await_add_event(wired.fake, wired.store)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, query="a=1&tag=x&tag=y"))
    assert resp.status_code == 200
    assert await task == AskAnswer(answer={"a": "1", "tag": ["x", "y"]}, reply_to=None, params=None)


async def test_post_body_wins_over_query(wired):
    task = asyncio.create_task(ask("Sign?", answer_format="external", link="{callback_url}", timeout=WAIT_TIMEOUT_S))
    await await_add_event(wired.fake, wired.store)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, query="a=1", body=b'{"b":2}'))
    assert resp.status_code == 200
    assert await task == AskAnswer(answer={"b": 2}, reply_to=None, params=None)


async def test_post_deeply_nested_body_400_not_500(wired):
    # A deeply-nested JSON OBJECT (not an array) isolates the PARSE-step recursion
    # catch: it would parse to a dict if json.loads didn't blow the recursion limit
    # first, so it can't 400 via the non-object guard — only via the parse except.
    await _seed(wired)
    body = (b'{"a":' * 6000) + b"1" + (b"}" * 6000)  # under the 64KiB cap
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=body))
    assert resp.status_code == 400


async def test_post_body_holding_a_non_finite_number_400_naming_why_and_nothing_is_recorded(wired):
    # JSON cannot carry the number: the callback answer is refused rather than recorded as null.
    await _seed(wired)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"x":NaN}'))
    assert resp.status_code == 400
    assert response_error(resp) == "the answer of interaction 'i1' holds a number JSON cannot carry (nan)"
    state = await wired.store.get_state(wired.fake, "i1")
    assert state is not None
    assert (state.status, state.response) == ("pending", None)


async def test_post_recursive_schema_400_not_500(wired):
    # A self-referential schema recurses to the body's depth; a deeply-nested body
    # under the size cap must yield 400, not a 500 from the validator blowup.
    schema = {"type": "object", "properties": {"a": {"$ref": "#"}}}
    await _seed(wired, schema=schema)
    nested: dict = {}
    cur = nested
    for _ in range(3000):
        cur["a"] = {}
        cur = cur["a"]
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=json.dumps(nested).encode()))
    assert resp.status_code == 400


async def test_post_json_headers_nosniff_nostore(wired):
    await _seed(wired)
    schema = {"type": "object", "required": ["x"]}
    req2 = _external_request(wired.store, "i2", "g2", schema)
    await wired.store.add(wired.fake, req2, idle_ttl=86400, ticket="TK2", ticket_ttl=60)
    for ticket, body, expect in [("TKT", b"{}", 200), ("TK2", b"{}", 400), ("NONE", b"{}", 404)]:
        resp = await router.callback(make_request("POST", path_params={"ticket": ticket}, body=body))
        assert resp.status_code == expect
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["x-content-type-options"] == "nosniff"


async def test_get_pending_confirm_page_no_state_change(wired):
    task = asyncio.create_task(ask("Sign?", answer_format="external", link="{callback_url}", timeout=WAIT_TIMEOUT_S))
    await await_add_event(wired.fake, wired.store)

    for _ in range(2):
        resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
        assert resp.status_code == 200
        assert b'<form method="post">' in bytes(resp.body)
        assert not task.done()  # GET never mutates

    # Finish so the task doesn't dangle.
    await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"ok":1}'))
    assert await task == AskAnswer(answer={"ok": 1}, reply_to=None, params=None)


async def test_head_on_a_confirm_link_is_answered_as_get_and_leaves_the_question_open(wired):
    await _seed_typed(wired, AnswerFormat.CONFIRM)

    head = await router.callback(make_request("HEAD", path_params={"ticket": "TKT"}))
    get = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))

    assert (head.status_code, head.headers) == (200, get.headers)
    state = await wired.store.get_state(wired.fake, "t1")
    assert state is not None
    assert state.status == "pending"


async def test_head_while_the_store_is_off_is_answered_as_get(wired):
    _off(wired)

    head = await router.callback(make_request("HEAD", path_params={"ticket": "TKT"}))
    get = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))

    assert (head.status_code, head.headers) == (404, get.headers)


async def test_get_answered_done_page(wired):
    await _seed(wired)
    prior = InteractionResponse(
        interaction_id="i1", answer={}, answered_by="system:external-callback", answered_at=datetime.now(UTC)
    )
    await wired.store.record_answer(wired.fake, prior, "g1", reply_ttl=60, ticket="TKT", ticket_ttl=86400)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    assert b"already been answered" in bytes(resp.body)


async def test_post_form_answer_honors_per_send_options(wired):
    # A per-send option value REPLACES the schema enum for this send, so a value outside
    # the published enum but inside the per-send list is accepted; one outside both is 400.
    schema = {"type": "object", "properties": {"color": {"type": "string", "enum": ["red", "blue"]}}}
    data = {"options": {"color": [{"value": "green"}, {"value": "amber"}]}}
    await _seed_form_payload(wired, format_payload={"schema": schema, "data": data})
    ok = await router.callback(
        make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": {"color": "green"}}')
    )
    assert ok.status_code == 200
    assert response_data(ok)["status"] == "answered"


async def test_post_form_answer_rejects_value_outside_per_send_options(wired):
    schema = {"type": "object", "properties": {"color": {"type": "string", "enum": ["red", "blue"]}}}
    data = {"options": {"color": [{"value": "green"}, {"value": "amber"}]}}
    await _seed_form_payload(wired, format_payload={"schema": schema, "data": data})
    # ``red`` is in the PUBLISHED enum but not the per-send list — rejected.
    resp = await router.callback(
        make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": {"color": "red"}}')
    )
    assert resp.status_code == 400
    assert response_error(resp) == "Choose one of the offered options"
    assert response_json(resp)["field"] == "color"


async def test_get_answered_form_ticket_returns_done_page(wired):
    schema = {"type": "object", "properties": {"x": {"type": "integer"}}}
    await _seed_form(wired, schema=schema)
    prior = InteractionResponse(
        interaction_id="i1", answer={"x": 1}, answered_by="system:external-callback", answered_at=datetime.now(UTC)
    )
    await wired.store.record_answer(wired.fake, prior, "g1", reply_ttl=60, ticket="TKT", ticket_ttl=86400)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    assert b"already been answered" in bytes(resp.body)


async def test_get_form_ticket_malformed_schema_500(wired):
    # A form record whose stored schema is not a dict cannot be rendered — a server
    # bug that answers a loud 500, never a blank page.
    await _seed_form(wired, schema="not-a-dict")
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 500


async def test_get_form_ticket_unsupported_property_type_500(wired):
    # A property type outside the supported subset is a loud 500 (logged reason),
    # never a half-rendered form silently dropping the field.
    schema = {"type": "object", "properties": {"blob": {"type": "array"}}}
    await _seed_form(wired, schema=schema)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 500


async def test_get_unknown_ticket_plain_404(wired):
    resp = await router.callback(make_request("GET", path_params={"ticket": "NOPE"}))
    assert resp.status_code == 404
    assert b"<form" not in bytes(resp.body)
    assert bytes(resp.body) == b"Not Found"


async def test_get_state_missing_plain_404(wired):
    await _seed(wired)
    await wired.store.prune_pending(wired.fake, "i1", "g1")
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 404
    assert b"<form" not in bytes(resp.body)
    assert bytes(resp.body) == b"Not Found"


async def test_get_html_is_byte_constant_and_headers(wired):
    await _seed(wired)
    resp = await router.callback(
        make_request("GET", path_params={"ticket": "TKT"}, query='x=<script>alert(1)</script>&y="><b>')
    )
    body = bytes(resp.body)
    assert b"<script>" not in body
    assert b'"><b>' not in body
    # The page is byte-for-byte the module constant — no request-derived value
    # (query, ticket, or path) is interpolated anywhere.
    assert body == _render_confirm_page(None).encode()
    assert resp.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["cache-control"] == "no-store"


async def test_get_single_and_multi_query_values(wired):
    task = asyncio.create_task(ask("Sign?", answer_format="external", link="{callback_url}", timeout=WAIT_TIMEOUT_S))
    await await_add_event(wired.fake, wired.store)
    # The confirm form POSTs back to the same URL with the query string.
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, query="a=1&tag=a&tag=b"))
    assert resp.status_code == 200
    assert await task == AskAnswer(answer={"a": "1", "tag": ["a", "b"]}, reply_to=None, params=None)


async def test_post_lost_race_is_already_answered(wired, monkeypatch):
    await _seed(wired)

    async def _lose(*args, **kwargs):
        return False

    monkeypatch.setattr(InteractionStore, "record_answer", _lose)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"ok":1}'))
    assert resp.status_code == 200
    assert response_data(resp)["status"] == "already_answered"


async def _expire(wired, interaction_id: str) -> None:
    """Close the question as its expiry does."""
    state = await wired.store.get_state(wired.fake, interaction_id)
    assert state is not None
    expired = InteractionResponse(
        interaction_id=interaction_id,
        answer=EXPIRY_ANSWER,
        answered_by=EXPIRY_ANSWERED_BY,
        answered_at=datetime.now(UTC),
    )
    assert await wired.store.record_answer(wired.fake, expired, state.group_id, 1)


async def test_get_of_a_question_its_expiry_closed_is_the_page_of_a_link_that_is_gone(wired):
    await _seed(wired)
    await _expire(wired, "i1")

    late = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    unknown = await router.callback(make_request("GET", path_params={"ticket": "NONE"}))

    assert (late.status_code, late.body, late.headers) == (404, unknown.body, unknown.headers)


async def test_post_to_a_question_its_expiry_closed_is_the_uniform_404(wired):
    await _seed(wired)
    await _expire(wired, "i1")

    late = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"ok":1}'))
    unknown = await router.callback(make_request("POST", path_params={"ticket": "NONE"}, body=b'{"ok":1}'))

    assert (late.status_code, late.body) == (404, unknown.body)


async def test_post_whose_question_expires_during_its_claim_is_the_uniform_404(wired, monkeypatch):
    await _seed(wired)
    claim = InteractionStore.record_answer

    async def _expired_first(self, r, response, *args, **kwargs):
        if response.answered_by != EXPIRY_ANSWERED_BY:
            await _expire(wired, "i1")
        return await claim(self, r, response, *args, **kwargs)

    monkeypatch.setattr(InteractionStore, "record_answer", _expired_first)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"ok":1}'))

    assert resp.status_code == 404
    assert response_error(resp) == "not found"


async def test_post_to_a_bound_question_its_expiry_closed_checks_the_secret_first(wired, verifier_registry):
    from tai42_contract.webhooks import WebhookVerificationError

    await _seed(wired, verifier=_BINDING)
    await _expire(wired, "i1")
    request = {"path_params": {"ticket": "TKT"}, "body": b'{"ok":1}'}

    verifier_registry.register("prov", RecordingVerifier(post_only=True, raise_exc=WebhookVerificationError("bad sig")))
    refused = await router.callback(make_request("POST", **request))
    verifier_registry.reset()
    verifier_registry.register("prov", RecordingVerifier(post_only=True))
    admitted = await router.callback(make_request("POST", **request))

    assert (refused.status_code, admitted.status_code) == (401, 404)


async def test_post_three_repeated_query_values(wired):
    task = asyncio.create_task(ask("Sign?", answer_format="external", link="{callback_url}", timeout=WAIT_TIMEOUT_S))
    await await_add_event(wired.fake, wired.store)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, query="tag=a&tag=b&tag=c"))
    assert resp.status_code == 200
    assert await task == AskAnswer(answer={"tag": ["a", "b", "c"]}, reply_to=None, params=None)


@pytest.mark.parametrize(("budget", "seconds"), [(60, 62), (-30, 2)])
async def test_the_reply_list_outlives_the_deadline_by_the_blocking_reads_grace(wired, monkeypatch, budget, seconds):
    settings = wired.settings.model_copy(update={"blocking_grace_seconds": 1.5})
    monkeypatch.setattr(callback_claim, "interactions_settings", lambda: settings)
    await wired.store.add(
        wired.fake, _external_request(wired.store, budget=budget), idle_ttl=86400, ticket="TKT", ticket_ttl=60
    )

    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"ok":1}'))

    assert resp.status_code == 200
    assert await wired.fake.ttl(wired.store.reply_key("i1")) == seconds


async def test_callback_answers_addressed_external_regardless_of_audience(wired):
    # The unauth ticket callback is NOT audience-gated: the ticket is the capability.
    req = _external_request(wired.store, iid="ext", gid="gext").model_copy(
        update={"audience": "alice", "audience_kind": "human"}
    )
    await wired.store.add(wired.fake, req, idle_ttl=86400, ticket="TKT", ticket_ttl=60)
    # No caller identity bound — an external answerer holds only the ticket.
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"approved":true}'))
    assert resp.status_code == 200
    assert response_data(resp)["status"] == "answered"


async def test_callback_bound_verifies_before_record(wired, verifier_registry):
    order: list[str] = []
    verifier_registry.register("prov", RecordingVerifier(post_only=True, order=order))
    await _seed(wired, verifier=_BINDING)

    # The route builds its own store instance, so spy on the class method: the
    # ticket/state reads share the fake redis, only record_answer is order-tracked.
    orig_record = InteractionStore.record_answer

    async def spy_record(self, *a, **k):
        order.append("record")
        return await orig_record(self, *a, **k)

    wired.monkeypatch.setattr(InteractionStore, "record_answer", spy_record)

    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"signed":true}'))
    assert resp.status_code == 200
    # Verify ran, and BEFORE the answer was recorded.
    assert order == ["verify", "record"]


async def test_callback_bound_verify_failure_401_ticket_unconsumed(wired, verifier_registry):
    from tai42_contract.webhooks import WebhookVerificationError

    verifier_registry.register("prov", RecordingVerifier(post_only=True, raise_exc=WebhookVerificationError("bad sig")))
    iid = await _seed(wired, verifier=_BINDING)

    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b"x"))
    assert resp.status_code == 401
    assert response_error(resp) == "webhook verification failed"
    # Nothing recorded — the question stays pending.
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.status == "pending"
    # The ticket is NOT consumed — it still resolves, so a legitimate retry works.
    assert await wired.store.resolve_ticket(wired.fake, "TKT") == iid


async def test_callback_bound_missing_verifier_500(wired, verifier_registry):
    # Binding names a verifier that is not registered -> fail closed 500.
    await _seed(wired, verifier={"verifier": "ghost", "config": {}})
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b"x"))
    assert resp.status_code == 500


@pytest.mark.parametrize(
    "stored",
    [
        {"name": "prov", "config": {"secret_env": "WH"}},
        {"verifier": "", "config": {}},
        {"verifier": "prov", "config": "not-an-object"},
        "prov",
        None,
    ],
)
async def test_callback_a_stored_binding_of_another_shape_fails_closed(wired, verifier_registry, stored):
    # A present ``verifier`` value that is not a ``{"verifier", "config"}`` binding is NEVER read
    # as an unbound ticket-only question: 500 with the constant body, nothing recorded, the
    # ticket unconsumed — even with a passing verifier registered under the ``name`` key's value.
    verifier_registry.register("prov", RecordingVerifier(post_only=True))
    request = _external_request(wired.store).model_copy(
        update={"format_payload": {"url": "https://ext.example/resource", "verifier": stored}}
    )
    await wired.store.add(wired.fake, request, idle_ttl=86400, ticket="TKT", ticket_ttl=60)
    iid = request.interaction_id
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"approved":true}'))
    assert resp.status_code == 500
    assert response_error(resp) == "webhook verification error"
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.status == "pending"
    assert await wired.store.resolve_ticket(wired.fake, "TKT") == iid


async def test_callback_get_bound_question_no_confirm_page(wired, verifier_registry):
    verifier_registry.register("prov", RecordingVerifier(post_only=True))
    await _seed(wired, verifier=_BINDING)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    # A verifier-bound question is server-to-server only: no confirm page, and the
    # response is the same constant 404 body an unknown ticket answers.
    assert resp.status_code == 404
    assert b"<form" not in bytes(resp.body)
    assert bytes(resp.body) == b"Not Found"


async def test_callback_get_bound_answered_is_404_not_done_page(wired, verifier_registry):
    # A bound question that has been ANSWERED must still 404 with the constant
    # body — never the 200 done page, which would reveal the answered state.
    verifier_registry.register("prov", RecordingVerifier(post_only=True))
    await _seed(wired, verifier=_BINDING)
    await _answer_bound(wired)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 404
    assert bytes(resp.body) == b"Not Found"
    assert b"already been answered" not in bytes(resp.body)


async def test_callback_get_bound_states_indistinguishable(wired, verifier_registry):
    # The property: for a verifier-bound question a GET on an unknown ticket, a
    # LIVE ticket, and an ANSWERED ticket are byte-identical — status, body, and
    # the two _BASE_HEADERS. A ticket holder learns nothing about the state.
    verifier_registry.register("prov", RecordingVerifier(post_only=True))

    unknown = await router.callback(make_request("GET", path_params={"ticket": "NOPE"}))

    await _seed(wired, verifier=_BINDING)
    live = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))

    await _answer_bound(wired)
    answered = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))

    for other in (live, answered):
        assert other.status_code == unknown.status_code
        assert bytes(other.body) == bytes(unknown.body)
        assert other.headers["cache-control"] == unknown.headers["cache-control"]
        assert other.headers["x-content-type-options"] == unknown.headers["x-content-type-options"]


async def test_callback_post_bound_answered_wrong_secret_is_401(wired, verifier_registry):
    # A wrong bridge secret on a bound + answered POST returns 401 from the
    # verifier, identical to a live one — the answered state is not revealed.
    from tai42_contract.webhooks import WebhookVerificationError

    verifier_registry.register("prov", RecordingVerifier(post_only=True, raise_exc=WebhookVerificationError("bad sig")))
    await _seed(wired, verifier=_BINDING)
    await _answer_bound(wired)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b"x"))
    assert resp.status_code == 401
    assert response_error(resp) == "webhook verification failed"


async def test_callback_post_bound_answered_correct_secret_is_idempotent_200(wired, verifier_registry):
    # The genuine provider-retry case: a bound + answered POST that PASSES
    # verification still gets the idempotent 200, and nothing is re-recorded.
    verifier_registry.register("prov", RecordingVerifier(post_only=True))  # accepts
    await _seed(wired, verifier=_BINDING)
    await _answer_bound(wired, answer={"x": 1})

    orig_record = InteractionStore.record_answer
    recorded: list = []

    async def spy_record(self, *a, **k):
        recorded.append(True)
        return await orig_record(self, *a, **k)

    wired.monkeypatch.setattr(InteractionStore, "record_answer", spy_record)

    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"signed":true}'))
    assert resp.status_code == 200
    assert response_data(resp)["status"] == "already_answered"
    # The recorded answer is untouched: the answered branch returns without
    # re-recording.
    assert recorded == []


async def test_callback_post_bound_live_and_answered_indistinguishable(wired, verifier_registry):
    # The property: the SAME failing-verification POST at a live bound question
    # and at an answered one yields byte-identical responses (status + body).
    from tai42_contract.webhooks import WebhookVerificationError

    verifier_registry.register("prov", RecordingVerifier(post_only=True, raise_exc=WebhookVerificationError("bad sig")))

    await _seed(wired, verifier=_BINDING)
    live = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b"x"))

    await _answer_bound(wired)
    answered = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b"x"))

    assert live.status_code == answered.status_code
    assert bytes(live.body) == bytes(answered.body)


async def test_callback_post_bound_answered_missing_verifier_500(wired, verifier_registry):
    # A bound + answered POST whose verifier cannot be constructed (name
    # unregistered) 500s because verification runs before the answered check —
    # a door that cannot authenticate must not report state.
    await _seed(wired, verifier={"verifier": "ghost", "config": {}})
    await _answer_bound(wired)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b"x"))
    assert resp.status_code == 500
    assert response_error(resp) == "webhook verification error"


async def test_unbound_external_callback_unchanged(wired):
    # No verifier binding -> the ticket alone authorizes, GET serves the confirm.
    await _seed(wired)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    assert bytes(resp.body) == _render_confirm_page(None).encode()


async def test_callback_post_only_empty_body_query_answer_denied(wired, verifier_registry):
    # A body-signature (post_only) verifier signs only the body. An empty-body POST
    # with a query-string answer must be DENIED — a replayed signature over an empty
    # body must never let ``?approved=true`` inject an answer.
    verifier_registry.register("prov", RecordingVerifier(post_only=True))
    iid = await _seed(wired, verifier=_BINDING)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, query="approved=true"))
    assert resp.status_code == 400
    assert response_error(resp) == _POST_ONLY_EMPTY_BODY_DENY
    # Nothing recorded: the question stays pending, the ticket is unconsumed.
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.status == "pending"
    assert await wired.store.resolve_ticket(wired.fake, "TKT") == iid


async def test_callback_non_post_only_empty_body_query_answer_accepted(wired, verifier_registry):
    # A header-signature (post_only=False) verifier keeps the empty-body/query path:
    # the verifier passes over the empty body and the query answer is accepted.
    header_verifier = RecordingVerifier(post_only=True)
    header_verifier.post_only = False
    verifier_registry.register("prov", header_verifier)
    iid = await _seed(wired, verifier=_BINDING)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, query="approved=true"))
    assert resp.status_code == 200
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.status == "answered"
    assert state.response is not None
    assert state.response.answer == {"approved": "true"}


async def test_callback_post_only_signed_body_accepted(wired, verifier_registry):
    # A passing post_only verifier over a NON-empty (signed) body is accepted — the
    # answer rides the signed body, so post_only only blocks the empty-body path.
    verifier_registry.register("prov", RecordingVerifier(post_only=True))
    iid = await _seed(wired, verifier=_BINDING)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"signed":true}'))
    assert resp.status_code == 200
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.status == "answered"
    assert state.response is not None
    assert state.response.answer == {"signed": True}


def test_add_frame_strips_verifier_and_flags_server_verified(wired):
    req = _external_request(wired.store, "iv", "gv", verifier=_BINDING)
    data = pending_frame(req)
    # The verifier config is stripped from the client frame...
    assert "verifier" not in (data["format_payload"] or {})
    # ...and replaced with a server_verified flag.
    assert data["server_verified"] is True
    # A non-verified external question carries no server_verified key.
    plain = pending_frame(_external_request(wired.store, "ip", "gp"))
    assert "server_verified" not in plain


async def test_callback_text_records_typed_str(wired):
    iid = await _seed_typed(wired, AnswerFormat.TEXT)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "yes"}'))
    assert resp.status_code == 200
    assert response_data(resp)["status"] == "answered"
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.response is not None
    assert state.response.answer == "yes"  # the TYPED str, not the envelope dict


class _ConversationSteps:
    """A conversations store that appends each write the answer door makes to ``steps``."""

    def __init__(self, steps: list[str], lookup: tuple[str | None, ConversationRecord | None]) -> None:
        self.steps = steps
        self.lookup = lookup
        self.settings = ConversationsSettings()

    async def ask_send_record(self, interaction_id: str) -> tuple[str | None, ConversationRecord | None]:
        return self.lookup

    async def record_newest_inbound(
        self, channel, our_identity, client_address, medium_message_id, *, retention_ttl_seconds
    ) -> None:
        self.steps.append(f"pointer {medium_message_id}")

    async def record_ask_reply(self, interaction_id: str, reply: AskReply, masks_reply):
        self.steps.append(f"reply {reply.medium_message_id}")
        send_id, record = self.lookup
        if send_id is None:
            return "unknown", None, None
        if record is None:
            return "gone", send_id, None
        return "recorded", send_id, record.model_copy(update={"ask_reply": reply})


def _ask_send(message_id: str = "s-1") -> ConversationRecord:
    now = datetime.now(UTC).timestamp()
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door=channel_door("chat-line"),
        thread_id="th-1",
        client_address="+15550002222",
        our_identity="+15550001111",
        origin="send",
        sent_by="ask",
        inbound_text="",
        answer_status="answered",
        answer="proceed?",
        delivery_status=DeliveryStatus.DELIVERED,
        ask=AskSend(interaction_id="t1", answer_format="text", sensitive=False),
        created_at=now,
        updated_at=now,
    )


def _conversation_steps(wired, lookup=None) -> list[str]:
    """Wire the answer door to a conversations store that records its writes, beside the claim."""
    steps: list[str] = []
    store = _ConversationSteps(steps, lookup if lookup is not None else ("s-1", _ask_send()))
    wired.monkeypatch.setattr(callback_claim, "conversations_settings", lambda: SimpleNamespace(in_memory=False))
    manager = serve_stores(serve_routes(wired.monkeypatch), records=store)
    wired.monkeypatch.setattr(callback_claim, "get_conversations_manager", lambda: manager)
    claim = InteractionStore.record_answer

    async def _claim(self, *args, **kwargs):
        steps.append("claim")
        return await claim(self, *args, **kwargs)

    wired.monkeypatch.setattr(InteractionStore, "record_answer", _claim)
    return steps


async def test_a_replys_medium_id_is_the_conversations_newest_inbound_before_its_claim(wired):
    steps = _conversation_steps(wired)
    await _seed_typed(wired, AnswerFormat.TEXT)

    resp = await router.callback(
        make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "yes", "medium_message_id": "m-2"}')
    )

    assert resp.status_code == 200
    assert response_data(resp)["status"] == "answered"
    assert steps == ["pointer m-2", "claim", "reply m-2"]


async def test_a_reply_that_loses_its_claim_is_the_newest_inbound_but_not_the_asks_reply(wired):
    steps = _conversation_steps(wired)
    await _seed_typed(wired, AnswerFormat.TEXT)

    async def _lose(self, *args, **kwargs):
        steps.append("claim")
        return False

    wired.monkeypatch.setattr(InteractionStore, "record_answer", _lose)
    resp = await router.callback(
        make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "yes", "medium_message_id": "m-3"}')
    )

    assert resp.status_code == 200
    assert response_data(resp)["status"] == "already_answered"
    assert steps == ["pointer m-3", "claim"]


async def test_a_reply_without_a_medium_id_writes_no_newest_inbound(wired):
    steps = _conversation_steps(wired)
    await _seed_typed(wired, AnswerFormat.TEXT)

    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "yes"}'))

    assert resp.status_code == 200
    assert steps == ["claim", "reply None"]


def _manual_line(wired, record: ConversationRecord) -> ManualInboundHooks:
    """Serve ``record``, the question's send record, on a route in manual mode; the hooks manager it emits on."""
    wired.monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    _conversation_steps(wired, ("s-1", record))
    for store in (mode_store_module, target_config_module):
        wired.monkeypatch.setattr(store, "client_ctx", client_ctx_yielding(wired.fake))
    serve_stores(
        serve_routes(wired.monkeypatch, _channel_route(channel="chat-line", initial_mode="manual")),
        records=_ConversationSteps([], ("s-1", record)),
    )
    hooks = ManualInboundHooks()
    wired.monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)
    return hooks


async def test_a_reply_posted_for_a_manual_threads_question_emits_the_event(wired):
    hooks = _manual_line(wired, _ask_send())
    await _seed_typed(wired, AnswerFormat.TEXT)

    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "yes"}'))
    await announcements_ended()

    assert response_data(resp)["status"] == "answered"
    [payload] = hooks.manual()
    place = (payload["message_id"], payload["door"], payload["channel"])
    assert place == ("s-1", "channel:chat-line", "chat-line")
    assert (payload["inbound_kind"], payload["answer"]) == ("answer", "yes")


@pytest.mark.parametrize("policy", list(AnswerMismatchPolicy))
async def test_a_refused_reply_posted_for_a_manual_threads_question_emits_the_refusal(policy, wired):
    hooks = _manual_line(wired, _ask_send())
    await _seed_typed(wired, AnswerFormat.CONFIRM, on_mismatch=policy)

    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "perhaps"}'))
    await announcements_ended()

    assert resp.status_code == 400
    [payload] = hooks.manual()
    assert (payload["inbound_kind"], payload["message_id"]) == ("refused_reply", "s-1")
    assert (payload["reply"], payload["reason"]) == ("perhaps", response_error(resp))


async def test_a_newest_inbound_write_fault_raises_before_anything_is_claimed(wired):
    steps = _conversation_steps(wired)
    iid = await _seed_typed(wired, AnswerFormat.TEXT)

    async def _broken(*args, **kwargs):
        raise ConnectionError("conversations store unreachable")

    wired.monkeypatch.setattr(_ConversationSteps, "record_newest_inbound", _broken)
    with pytest.raises(ConnectionError):
        await router.callback(
            make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "yes", "medium_message_id": "m-2"}')
        )

    assert steps == []
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.status == "pending"
    assert await wired.fake.lrange(wired.store.reply_key(iid), 0, -1) == []


async def test_a_reply_whose_send_record_is_gone_writes_no_newest_inbound(wired, caplog):
    steps = _conversation_steps(wired, lookup=("s-1", None))
    await _seed_typed(wired, AnswerFormat.TEXT)

    with caplog.at_level(logging.WARNING):
        resp = await router.callback(
            make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "yes", "medium_message_id": "m-2"}')
        )

    assert resp.status_code == 200
    assert response_data(resp)["status"] == "answered"
    assert steps == ["claim", "reply m-2"]
    gone = [message for message in caplog.messages if "t1" in message and "s-1" in message and "gone" in message]
    assert len(gone) == 1


async def test_callback_records_answer_params(wired):
    # A POST may carry opaque enrichment beside the answer; the door
    # validates it against the shared entry-param bounds and records it onto the response's
    # params, the answer-seam counterpart of a bridged turn's entry params.
    iid = await _seed_typed(wired, AnswerFormat.TEXT)
    resp = await router.callback(
        make_request(
            "POST",
            path_params={"ticket": "TKT"},
            body=b'{"answer": "yes", "params": {"reply_id": "wamid.X"}}',
        )
    )
    assert resp.status_code == 200
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.response is not None
    assert state.response.answer == "yes"
    assert state.response.params == {"reply_id": "wamid.X"}


async def test_callback_without_params_records_none(wired):
    # Absent params keep the envelope byte-identical to a plain answer.
    iid = await _seed_typed(wired, AnswerFormat.TEXT)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "yes"}'))
    assert resp.status_code == 200
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.response is not None
    assert state.response.params is None


async def test_callback_rejects_invalid_params(wired):
    # A params object over the shared transport bounds is refused with a 400 before the answer
    # is recorded — the caller stays blocked.
    await _seed_typed(wired, AnswerFormat.TEXT)
    resp = await router.callback(
        make_request(
            "POST",
            path_params={"ticket": "TKT"},
            body=b'{"answer": "yes", "params": {"bad key": "x"}}',
        )
    )
    assert resp.status_code == 400
    # The door REFUSES (never drops): the bound refusal text names the key, never a value.
    assert response_error(resp).startswith("invalid params: params key 'bad key' must match")
    state = await wired.store.get_state(wired.fake, "t1")
    assert state is not None
    assert state.status == "pending"


async def test_callback_rejects_non_object_params(wired):
    await _seed_typed(wired, AnswerFormat.TEXT)
    resp = await router.callback(
        make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "yes", "params": ["nope"]}')
    )
    assert resp.status_code == 400
    state = await wired.store.get_state(wired.fake, "t1")
    assert state is not None
    assert state.status == "pending"


async def test_callback_confirm_records_typed_bool(wired):
    iid = await _seed_typed(wired, AnswerFormat.CONFIRM)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": false}'))
    assert resp.status_code == 200
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.response is not None
    assert state.response.answer is False


async def test_callback_select_records_chosen_option(wired):
    iid = await _seed_typed(wired, AnswerFormat.SELECT, options=["red", "blue"])
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "blue"}'))
    assert resp.status_code == 200
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.response is not None
    assert state.response.answer == "blue"


async def test_callback_select_rejects_unknown_option(wired):
    await _seed_typed(wired, AnswerFormat.SELECT, options=["red", "blue"])
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "green"}'))
    assert resp.status_code == 400
    state = await wired.store.get_state(wired.fake, "t1")
    assert state is not None
    assert state.status == "pending"  # caller stays blocked


async def test_callback_typed_wrong_type_400(wired):
    await _seed_typed(wired, AnswerFormat.TEXT)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": 7}'))
    assert resp.status_code == 400
    # A format-validation rejection is re-answerable in place: the door signals it
    # with ``retry_in_place`` so a correlated channel keeps the ask live.
    assert response_json(resp) == {"error": "answer must be a string", "retry_in_place": True}


async def test_callback_typed_missing_answer_key_400(wired):
    await _seed_typed(wired, AnswerFormat.TEXT)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"text": "yes"}'))
    assert resp.status_code == 400
    assert response_json(resp) == {"error": "body must contain 'answer'"}


async def test_callback_confirm_empty_body_records_true(wired):
    # The GET-confirm page's form POSTs an empty body: an affirmative tap.
    iid = await _seed_typed(wired, AnswerFormat.CONFIRM)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b""))
    assert resp.status_code == 200
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    assert state.response is not None
    assert state.response.answer is True


@pytest.mark.parametrize(("fmt", "options"), [(AnswerFormat.TEXT, None), (AnswerFormat.SELECT, ["red", "blue"])])
async def test_callback_non_confirm_empty_body_400(wired, fmt, options):
    await _seed_typed(wired, fmt, options=options)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b""))
    assert resp.status_code == 400
    assert response_json(resp) == {"error": "body must contain 'answer'"}


@pytest.mark.parametrize(("fmt", "options"), [(AnswerFormat.TEXT, None), (AnswerFormat.SELECT, ["red", "blue"])])
async def test_get_typed_value_format_serves_reply_page(wired, fmt, options):
    # These formats reject the confirm form's empty-body POST, so GET serves
    # the byte-constant awaiting-reply page — no form, no action that can fail.
    await _seed_typed(wired, fmt, options=options)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    body = bytes(resp.body)
    assert body == _render_awaiting_page(None).encode()
    assert b"<form" not in body
    assert resp.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'"
    state = await wired.store.get_state(wired.fake, "t1")
    assert state is not None
    assert state.status == "pending"  # GET never mutates


async def test_get_channel_confirm_serves_confirm_page(wired):
    # confirm keeps the tappable page: its empty-body POST records True.
    await _seed_typed(wired, AnswerFormat.CONFIRM)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    assert bytes(resp.body) == _render_confirm_page(None).encode()


async def test_get_channel_confirm_draws_the_caller_confirm_label(wired):
    # The confirm page's button reads the caller's wording.answer.confirm, escaped.
    request = _typed_request(wired.store, AnswerFormat.CONFIRM).model_copy(
        update={"format_payload": {"wording": {"answer": {"confirm": "Yes, <ship> it"}}}}
    )
    await wired.store.add(wired.fake, request, idle_ttl=86400, ticket="TKT", ticket_ttl=60)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    assert '<button type="submit" dir="auto">Yes, &lt;ship&gt; it</button>' in body
    assert "<ship>" not in body


async def test_get_channel_confirm_draws_the_caller_page_copy(wired):
    # The confirm page's title/heading/sentence read the caller's wording.answer_page.confirm, escaped.
    request = _typed_request(wired.store, AnswerFormat.CONFIRM).model_copy(
        update={
            "format_payload": {
                "wording": {"answer_page": {"confirm": {"heading": "Aprobar", "text": "Toca para enviar"}}}
            }
        }
    )
    await wired.store.add(wired.fake, request, idle_ttl=86400, ticket="TKT", ticket_ttl=60)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    assert "<title>Aprobar</title>" in body
    assert '<h1 dir="auto">Aprobar</h1>' in body
    assert '<p dir="auto">Toca para enviar</p>' in body


async def test_get_answered_done_page_draws_the_caller_copy(wired):
    # The done page served for an answered interaction reads wording.answer_page.done, escaped.
    request = _typed_request(wired.store, AnswerFormat.CONFIRM).model_copy(
        update={"format_payload": {"wording": {"answer_page": {"done": {"heading": "Listo", "text": "Ya respondido"}}}}}
    )
    await wired.store.add(wired.fake, request, idle_ttl=86400, ticket="TKT", ticket_ttl=60)
    prior = InteractionResponse(
        interaction_id="t1", answer=True, answered_by="system:external-callback", answered_at=datetime.now(UTC)
    )
    await wired.store.record_answer(wired.fake, prior, "tg1", reply_ttl=60, ticket="TKT", ticket_ttl=86400)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    assert '<h1 dir="auto">Listo</h1>' in body
    assert '<p dir="auto">Ya respondido</p>' in body


async def test_get_awaiting_page_draws_the_caller_copy(wired):
    # The awaiting-reply page served for a text ask reads wording.answer_page.awaiting, escaped.
    request = _typed_request(wired.store, AnswerFormat.TEXT).model_copy(
        update={
            "format_payload": {
                "wording": {"answer_page": {"awaiting": {"heading": "Esperando", "text": "Responde en el canal"}}}
            }
        }
    )
    await wired.store.add(wired.fake, request, idle_ttl=86400, ticket="TKT", ticket_ttl=60)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    assert "<title>Esperando</title>" in body
    assert '<h1 dir="auto">Esperando</h1>' in body
    assert '<p dir="auto">Responde en el canal</p>' in body


async def test_pending_frame_channel_is_conditional(wired):
    # The add frame carries ``channel`` when the request has one and omits the
    # key otherwise — the exact ``server_verified`` conditional-key shape.
    with_channel = _typed_request(wired.store, AnswerFormat.TEXT)
    assert pending_frame(with_channel)["channel"] == "chan"
    without_channel = _external_request(wired.store)
    assert "channel" not in pending_frame(without_channel)


def test_pending_frame_attribution_is_conditional(wired):
    # recipient/origin/audience each ride the add frame when set and are ABSENT
    # (no key, not null) when None — the additive channel/media idiom.
    base = _plain_request(wired.store, AnswerFormat.TEXT)
    bare = pending_frame(base)
    assert "recipient" not in bare
    assert "origin" not in bare
    assert "audience" not in bare

    attributed = base.model_copy(
        update={"recipient": "+15550001111", "origin": "run-xyz", "audience": "alice", "audience_kind": "human"}
    )
    data = pending_frame(attributed)
    # A delivery address rides as-is, unmasked, on this authed operator feed.
    assert data["recipient"] == "+15550001111"
    assert data["origin"] == "run-xyz"
    assert data["audience"] == "alice"


def test_pending_frame_attribution_leaves_verifier_strip_intact(wired):
    # Attribution keys are additive: a verifier-bound external question still
    # strips its verifier and flags server_verified alongside the audience key.
    req = _external_request(wired.store, "iva", "gva", verifier=_BINDING).model_copy(
        update={"audience": "alice", "audience_kind": "human"}
    )
    data = pending_frame(req)
    assert "verifier" not in (data["format_payload"] or {})
    assert data["server_verified"] is True
    assert data["audience"] == "alice"


# -- the store-unconfigured OFF gate ------------------------------------
# With no interactions Redis the surface is honestly OFF. The gate reads the presence
# env fresh, so delenv-ing BOTH the feature var and the shared default (overriding the
# autouse setenv) forces it.


async def test_callback_get_off_when_store_unconfigured_plain_404(wired):
    # The unauthenticated callback route answers its OWN uniform 404 when the store is
    # OFF — byte-identical to an unknown ticket, never a discriminable 501 oracle.
    wired.monkeypatch.delenv("INTERACTIONS_REDIS_URL", raising=False)
    wired.monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 404
    assert bytes(resp.body) == b"Not Found"


async def test_callback_post_off_when_store_unconfigured_json_404(wired):
    # The POST callback door mirrors the unknown-ticket 404 JSON body when the store
    # is OFF — the outsider learns nothing about the store's absence.
    wired.monkeypatch.delenv("INTERACTIONS_REDIS_URL", raising=False)
    wired.monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b"{}"))
    assert resp.status_code == 404
    assert response_json(resp) == {"error": "not found"}


async def test_callback_post_size_cap_identical_off_and_configured(wired):
    # The size cap must not oracle the store's presence: an oversized POST answers a
    # byte-identical 413 whether the store is OFF or configured-but-ticket-unknown, and a
    # normal POST answers the byte-identical uniform 404 in both states. (Configured uses
    # the wired fake Redis; the ticket "NOPE" resolves to nothing → the same 404 an OFF
    # door serves, so the size guard is the ONLY reason 413 differs from 404.)
    wired.settings.callback_max_body_bytes = 10
    oversized = b"x" * 100

    # Configured-but-ticket-unknown (autouse fixture leaves the store on).
    big_on = await router.callback(make_request("POST", path_params={"ticket": "NOPE"}, body=oversized))
    small_on = await router.callback(make_request("POST", path_params={"ticket": "NOPE"}, body=b"{}"))

    # OFF: same door, no store.
    _off(wired)
    big_off = await router.callback(make_request("POST", path_params={"ticket": "NOPE"}, body=oversized))
    small_off = await router.callback(make_request("POST", path_params={"ticket": "NOPE"}, body=b"{}"))

    assert big_on.status_code == big_off.status_code == 413
    assert bytes(big_on.body) == bytes(big_off.body)
    assert small_on.status_code == small_off.status_code == 404
    assert bytes(small_on.body) == bytes(small_off.body)


async def test_callback_post_oversized_query_413_when_off(wired):
    # The query-string leg of the cap fires in the OFF gate too — an oversized query
    # answers 413, not the uniform 404.
    wired.settings.callback_max_body_bytes = 10
    _off(wired)
    resp = await router.callback(make_request("POST", path_params={"ticket": "NOPE"}, query="a=" + "z" * 100))
    assert resp.status_code == 413


async def test_post_reads_the_body_once(wired, monkeypatch):
    # The size guard's bounded read is the one read of the body: the claim takes those bytes. The
    # read is counted in the namespace the size guard resolves its globals from.
    guard_globals = callback_post_size_guard.__globals__
    reads = []
    real_read = guard_globals["read_bounded_body"]

    async def _counting_read(request, cap):
        reads.append(cap)
        return await real_read(request, cap)

    monkeypatch.setitem(guard_globals, "read_bounded_body", _counting_read)
    task = asyncio.create_task(ask("Sign?", answer_format="external", link="{callback_url}", timeout=WAIT_TIMEOUT_S))
    await await_add_event(wired.fake, wired.store)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"signed":true}'))
    assert resp.status_code == 200
    assert await task == AskAnswer(answer={"signed": True}, reply_to=None, params=None)
    assert len(reads) == 1


# -- the deployment's words on the callback page's gone and fault answers ------


def _set_callback_words(wired, **env: str) -> None:
    # The deployment's env read into the settings object the callback door is wired with.
    from tai42_skeleton.interactions.settings import InteractionsSettings

    for name, value in env.items():
        wired.monkeypatch.setenv(name, value)
    settings = InteractionsSettings()
    wire_door_settings(wired.monkeypatch, settings)


async def test_every_gone_answer_carries_the_deployments_gone_text(wired, verifier_registry):
    _set_callback_words(wired, INTERACTIONS_CALLBACK_GONE_TEXT="Este enlace ya no está disponible.")
    gone = "Este enlace ya no está disponible.".encode()

    # An unknown ticket.
    resp = await router.callback(make_request("GET", path_params={"ticket": "NOPE"}))
    assert (resp.status_code, bytes(resp.body)) == (404, gone)
    # A pruned state.
    await _seed(wired)
    await wired.store.prune_pending(wired.fake, "i1", "g1")
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert (resp.status_code, bytes(resp.body)) == (404, gone)
    # A verifier-bound question.
    verifier_registry.register("prov", RecordingVerifier(post_only=True))
    await _seed(wired, ticket="BOUND", iid="i2", gid="g2", verifier=_BINDING)
    resp = await router.callback(make_request("GET", path_params={"ticket": "BOUND"}))
    assert (resp.status_code, bytes(resp.body)) == (404, gone)
    # The store switched off.
    wired.monkeypatch.delenv("INTERACTIONS_REDIS_URL", raising=False)
    wired.monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert (resp.status_code, bytes(resp.body)) == (404, gone)


@pytest.mark.parametrize("name", ["INTERACTIONS_CALLBACK_GONE_TEXT", "INTERACTIONS_CALLBACK_FAULT_TEXT"])
def test_a_blank_callback_text_is_refused_at_settings_load(monkeypatch, name):
    from pydantic import ValidationError

    from tai42_skeleton.interactions.settings import InteractionsSettings

    monkeypatch.setenv(name, "   ")
    with pytest.raises(ValidationError, match="must not be blank"):
        InteractionsSettings()


@pytest.mark.parametrize(
    "schema",
    ["not-a-dict", {"type": "object", "properties": {"blob": {"type": "array"}}}],
)
async def test_an_unrenderable_form_record_answers_the_deployments_fault_text(wired, schema):
    _set_callback_words(wired, INTERACTIONS_CALLBACK_FAULT_TEXT="Algo salió mal.")
    await _seed_form(wired, schema=schema)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 500
    assert bytes(resp.body) == "Algo salió mal.".encode()


async def test_an_unrenderable_form_record_answers_the_default_fault_text(wired):
    await _seed_form(wired, schema="not-a-dict")
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert (resp.status_code, bytes(resp.body)) == (500, b"Internal Server Error")


_BROKEN_WORDING = {"answer_page": {"bogus": {}}}


async def _seed_broken_wording(wired, fmt: AnswerFormat, *, answered: bool) -> None:
    # A record whose stored wording fails ``Wording``: every write door validates it, so the stored
    # request is overwritten in place, as a record that bypassed the ask door would read.
    request = _typed_request(wired.store, fmt)
    await wired.store.add(wired.fake, request, idle_ttl=86400, ticket="TKT", ticket_ttl=60)
    stored = json.loads(request.model_dump_json())
    stored["format_payload"] = {"wording": _BROKEN_WORDING}
    await wired.fake.hset(wired.store.state_key("t1"), "request", json.dumps(stored))
    if answered:
        prior = InteractionResponse(
            interaction_id="t1", answer=True, answered_by="system:external-callback", answered_at=datetime.now(UTC)
        )
        await wired.store.record_answer(wired.fake, prior, "tg1", reply_ttl=60, ticket="TKT", ticket_ttl=86400)


@pytest.mark.parametrize(
    ("fmt", "answered"),
    [(AnswerFormat.CONFIRM, False), (AnswerFormat.TEXT, False), (AnswerFormat.CONFIRM, True)],
    ids=["confirm", "awaiting", "answered"],
)
async def test_a_stored_wording_that_fails_the_model_answers_the_fault_text(wired, caplog, fmt, answered):
    _set_callback_words(wired, INTERACTIONS_CALLBACK_FAULT_TEXT="Algo salió mal.")
    await _seed_broken_wording(wired, fmt, answered=answered)

    with caplog.at_level("ERROR"):
        resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))

    assert resp.status_code == 500
    assert resp.media_type == "text/plain"
    assert bytes(resp.body) == "Algo salió mal.".encode()
    assert any("t1" in record.getMessage() for record in caplog.records if record.levelname == "ERROR")


async def _seed_free_session_ask(wired, *, schema=None) -> None:
    request = _typed_request(wired.store, AnswerFormat.TEXT).model_copy(
        update={
            "answer_format": AnswerFormat.FREE,
            "format_payload": {"schema": schema} if schema is not None else None,
            "session": "s1",
            "payload": {"tool": "execute"},
        }
    )
    await wired.store.add(
        wired.fake, InteractionRequest.model_validate(request.model_dump()), idle_ttl=86400, ticket="TKT", ticket_ttl=60
    )


@pytest.mark.parametrize(
    ("schema", "text", "value"),
    [
        (None, "42", 42),
        (None, '{"approve": true}', {"approve": True}),
        (None, "done for now", "done for now"),
        ({"type": "string"}, "42", "42"),
        ({"type": "string"}, '"yes"', '"yes"'),
        ({"type": "number"}, "42", 42),
    ],
    ids=["no-schema-value", "no-schema-object", "no-schema-text", "string-42", "string-quoted", "number-42"],
)
async def test_post_a_free_ask_s_reply_text_is_recorded_as_the_reply_reader_reads_it(wired, schema, text, value):
    await _seed_free_session_ask(wired, schema=schema)
    resp = await router.callback(
        make_request("POST", path_params={"ticket": "TKT"}, body=json.dumps({"answer": text}).encode())
    )
    assert resp.status_code == 200
    state = await wired.store.get_state(wired.fake, "t1")
    assert state is not None
    assert state.response is not None
    assert state.response.answer == value


@pytest.mark.parametrize(
    ("schema", "answer", "error"),
    [
        ({"type": "number"}, "soon", "answer does not match schema: as text, the reply is not of type 'number'"),
        (
            {"type": "object", "required": ["approve"]},
            "{}",
            "answer does not match schema: as text, the reply is not of type 'object'; "
            "as a value, 'approve' is a required property",
        ),
        ({"type": "number"}, 42, "answer must be a string"),
    ],
    ids=["unparsed-text", "a-value-missing-the-schema", "a-value-that-is-no-text"],
)
async def test_post_a_free_ask_s_reply_the_reader_refuses_is_refused_and_the_ask_stands(wired, schema, answer, error):
    await _seed_free_session_ask(wired, schema=schema)
    resp = await router.callback(
        make_request("POST", path_params={"ticket": "TKT"}, body=json.dumps({"answer": answer}).encode())
    )
    assert resp.status_code == 400
    assert response_json(resp) == {"error": error, "retry_in_place": True}
    state = await wired.store.get_state(wired.fake, "t1")
    assert state is not None
    assert state.status == "pending"


async def test_post_form_answer_stores_an_optional_field_left_empty_as_it_came(wired):
    properties = {"note": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}}}
    await _seed_form(wired, schema={"type": "object", "properties": properties})
    resp = await router.callback(
        make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": {"note": "", "tags": []}}')
    )
    assert resp.status_code == 200
    state = await wired.store.get_state(wired.fake, "i1")
    assert state is not None
    assert state.response is not None
    assert state.response.answer == {"note": "", "tags": []}
