"""The Flow data endpoint: auth, decrypt, action dispatch, and the react ↔ vendor-wire translation."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import logging
import traceback
from collections.abc import Collection, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from starlette.responses import Response
from tai42_contract.channels import ChannelInputError
from tai42_contract.interactions import (
    AnswerFormat,
    FieldChangedEvent,
    FormReactionHandlerError,
    FormReactionRequestError,
    FormShapeError,
    FormShapeKind,
    PageAdvancedEvent,
    QuestionFormat,
    SubmittedEvent,
)
from tai42_kit.settings import reset_all_settings

from tai42_channel_whatsapp.endpoint_form_sidecar import (
    EndpointForm,
    cache_endpoint_form,
    drop_endpoint_form,
)
from tai42_channel_whatsapp.flow_crypto import request_plaintext_max_bytes
from tai42_channel_whatsapp.flow_form_sidecar import cache_flow_form
from tai42_channel_whatsapp.flows import build_form_flow, form_date_bounds
from tai42_channel_whatsapp.flows_components import payload_labels
from tai42_channel_whatsapp.flows_date_time import split_schema
from tai42_channel_whatsapp.flows_dates import schema_without_date_bound_values
from tai42_channel_whatsapp.flows_endpoint import ENDPOINT_BODY_MAX_BYTES, echoed_screen_data_max_bytes
from tai42_channel_whatsapp.flows_resolve import pages_without_picture_content
from tai42_channel_whatsapp.flows_send_data import build_flow_data
from tai42_channel_whatsapp.inbound.form_geometry import screen_fields
from tai42_channel_whatsapp.inbound.step_values import partial_values

from .conftest import (
    APP_SECRET,
    PHONE_NUMBER_ID,
    PICTURE_JPEG,
    WA_ID,
    FakePictureFetch,
    FakeRedis,
    _StubApp,
    _StubInteractions,
    ask_token,
    build_request,
    cache_form,
    compute_signature,
    notice_token,
    phone_footer_payload,
    phone_payload,
    route_at,
)


async def _seed_form(
    question: str,
    schema: dict[str, Any],
    pages: list[dict[str, Any]] | None,
    *,
    reactions: dict[str, Any] | None = None,
    invalid: dict[str, str] | None = None,
) -> None:
    """Cache a form over ``schema`` and ``pages`` with ``reactions`` and ``invalid`` and nothing else set."""
    form = EndpointForm(
        schema=schema,
        pages=pages,
        reactions=reactions,
        option_fields=[],
        invalid=invalid or {},
        required={},
    )
    await cache_form(question, form)


def test_partial_values_unwraps_a_single_pick_chips_string():
    # A single-pick chips string's partial value arrives as a one-element list and is unwrapped to
    # the string the react facet type-checks; an unfilled (empty-list) chips is omitted.
    props = {"pick": {"type": "string", "enum": ["a", "b", "c"], "control": "chips"}}
    assert partial_values({"pick": ["b"], "tai42_event": "field_changed"}, props) == {"pick": "b"}
    assert partial_values({"pick": []}, props) == {}


def test_partial_values_splits_a_merged_range_object_onto_the_two_date_keys():
    props = {
        "start": {"type": "string", "format": "date"},
        "end": {"type": "string", "format": "date", "rangeStart": "start"},
    }
    data = {"start": {"start-date": "2026-05-01", "end-date": "2026-05-04"}, "tai42_event": "submitted"}
    assert partial_values(data, props) == {"start": "2026-05-01", "end": "2026-05-04"}


_FLOW_PATH = "/flow-data"
_QUESTION_ID = "int-react-1"
# The built-in text a refusal's pop-up opens with, before its list of fields.
_REFUSED = "Invalid submission, please check your answers."
_SCHEMA = {
    "type": "object",
    "properties": {
        "tier": {"type": "string", "enum": ["g", "s"]},
        "level": {"type": "integer"},
        "total": {"type": "string"},
    },
    "required": ["tier"],
}
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PRIVATE_PEM = _KEY.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
).decode()


@pytest.fixture
def flow_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("CHANNEL_WHATSAPP_APP_SECRET", APP_SECRET)
    monkeypatch.setenv("CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY", _PRIVATE_PEM)
    monkeypatch.setenv("CHANNEL_WHATSAPP_REDIS_URL", "redis://test/0")
    reset_all_settings()
    yield
    reset_all_settings()


@pytest.fixture
def flow_handler(stub_app: _StubApp):
    return route_at(stub_app, _FLOW_PATH).handler


def _encrypt(payload: dict[str, Any]) -> tuple[bytes, bytes, bytes]:
    aes_key = b"0123456789abcdef"
    iv = b"fedcba9876543210"
    encrypted_aes_key = _KEY.public_key().encrypt(
        aes_key, padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
    )
    ciphertext = AESGCM(aes_key).encrypt(iv, json.dumps(payload).encode(), None)
    envelope = {
        "encrypted_aes_key": base64.b64encode(encrypted_aes_key).decode(),
        "initial_vector": base64.b64encode(iv).decode(),
        "encrypted_flow_data": base64.b64encode(ciphertext).decode(),
    }
    body = json.dumps(envelope).encode()
    return body, aes_key, iv


def _request(payload: dict[str, Any], *, sign: bool = True, body_override: bytes | None = None):
    body, aes_key, iv = _encrypt(payload)
    if body_override is not None:
        body = body_override
    headers = {"host": "public.example", "content-type": "application/json"}
    if sign:
        headers["x-hub-signature-256"] = compute_signature(body, APP_SECRET)
    return (
        build_request(method="POST", path="/api/channels/whatsapp/flow-data", body=body, headers=headers),
        aes_key,
        iv,
    )


def _decrypt_response(response: Response, aes_key: bytes, iv: bytes) -> dict[str, Any]:
    flipped = bytes(b ^ 0xFF for b in iv)
    ciphertext = base64.b64decode(response.body)
    return json.loads(AESGCM(aes_key).decrypt(flipped, ciphertext, None))


def _reacting_form(
    schema: dict[str, Any], pages: list[dict[str, Any]] | None, *, choices: list[str] | None = None
) -> EndpointForm:
    # A reacting form declaring every trigger these legs fire: each field's change, each page's
    # advance (the page-less form's one page is "Form") and the submit.
    titles = [page["title"] for page in pages] if pages else ["Form"]
    reactions = {
        "field_changed": list(schema["properties"]),
        "page_advanced": titles,
        "submitted": True,
        "choices": choices or [],
    }
    return EndpointForm(schema=schema, pages=pages, reactions=reactions, option_fields=[], invalid={}, required={})


async def _seed(
    fake_redis: FakeRedis, *, pages: list[dict[str, Any]] | None = None, choices: list[str] | None = None
) -> None:
    await cache_form(_QUESTION_ID, _reacting_form(_SCHEMA, pages, choices=choices))


async def test_ping_returns_the_health_response(flow_env, flow_handler, fake_redis: FakeRedis):
    request, aes_key, iv = _request({"version": "3.0", "action": "ping"})
    response = await flow_handler(request)
    assert response.status_code == 200
    assert _decrypt_response(response, aes_key, iv) == {"data": {"status": "active"}}


async def test_init_action_is_a_benign_no_op(flow_env, flow_handler, fake_redis: FakeRedis):
    request, aes_key, iv = _request(
        {"version": "3.0", "action": "INIT", "screen": "SCREEN_A", "flow_token": ask_token(_QUESTION_ID)}
    )
    response = await flow_handler(request)
    assert _decrypt_response(response, aes_key, iv) == {"screen": "SCREEN_A", "data": {}}


async def test_bad_signature_is_432(flow_env, flow_handler, fake_redis: FakeRedis):
    request, _, _ = _request({"action": "ping"}, sign=False)
    response = await flow_handler(request)
    assert response.status_code == 432


async def test_undecryptable_body_is_421(flow_env, flow_handler, fake_redis: FakeRedis):
    request, _, _ = _request(
        {"action": "ping"}, body_override=b'{"encrypted_aes_key":"xx","initial_vector":"xx","encrypted_flow_data":"xx"}'
    )
    response = await flow_handler(request)
    assert response.status_code == 421


_GONE_TEXTS = {"question_unavailable": {"en": "That form is closed.", "he": "הטופס נסגר."}}


async def _settle(question: str) -> None:
    await _seed_form(question, _SCHEMA, None)
    await drop_endpoint_form(question)


async def _pass_the_deadline(question: str) -> None:
    form = EndpointForm(schema=_SCHEMA, pages=None, reactions=None, option_fields=[], invalid={}, required={})
    await cache_endpoint_form(question, form, datetime.now(UTC) - timedelta(seconds=1))


async def _lose_the_records(question: str) -> None:
    """Nothing of the question is left."""


async def _gone(flow_handler, token: object) -> Response:
    data = {"tai42_event": "submitted", "tier": "g"}
    request, _, _ = _request({"action": "data_exchange", "flow_token": token, "screen": "SCREEN_A", "data": data})
    return await flow_handler(request)


@pytest.mark.parametrize(
    ("language", "shown"),
    [
        ("en", "That form is closed."),
        ("he", "הטופס נסגר."),
        # The route sets nothing for this language: the built-in text.
        ("fr", "This question is no longer available."),
    ],
)
@pytest.mark.parametrize("close", [_settle, _pass_the_deadline, _lose_the_records])
async def test_a_step_of_a_form_no_longer_open_is_told_so_in_the_persons_language(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, close, language: str, shown: str
):
    stub_app.conversations.routes[PHONE_NUMBER_ID] = _GONE_TEXTS
    stub_app.conversations.languages[WA_ID] = language
    await close(_QUESTION_ID)
    response = await _gone(flow_handler, ask_token(_QUESTION_ID))
    assert response.status_code == 427
    assert response.headers["content-type"] == "application/json"
    assert json.loads(bytes(response.body)) == {"error_msg": shown}


async def test_a_step_of_an_ask_less_form_whose_records_are_gone_is_told_so_in_the_routes_text(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    stub_app.conversations.routes[PHONE_NUMBER_ID] = _GONE_TEXTS
    response = await _gone(flow_handler, notice_token("hash9"))
    assert response.status_code == 427
    assert json.loads(bytes(response.body)) == {"error_msg": "That form is closed."}


@pytest.mark.parametrize("token", ["int-react-1", "unused", "", None, "tai42-f:only:two", "tai42-nf:hash1:nonce1", 7])
async def test_a_step_whose_token_is_none_of_ours_is_told_so_in_the_built_in_text(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, token: object
):
    stub_app.conversations.routes[PHONE_NUMBER_ID] = _GONE_TEXTS
    response = await _gone(flow_handler, token)
    assert response.status_code == 427
    assert json.loads(bytes(response.body)) == {"error_msg": "This question is no longer available."}


@pytest.mark.parametrize("case", ["gone", "ask-less gone", "no marker", "undeclared trigger", "reaction", "handler"])
async def test_no_log_line_holds_the_token_or_the_persons_number(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, caplog: pytest.LogCaptureFixture, case: str
):
    caplog.set_level(logging.DEBUG)
    token, named = ask_token(_QUESTION_ID), _QUESTION_ID
    if case == "ask-less gone":
        token, named = notice_token("hash9"), "hash9"
    elif case != "gone":
        await _seed(fake_redis)
    if case == "undeclared trigger":
        form = dataclasses.replace(_reacting_form(_SCHEMA, None), reactions={"submitted": True})
        await cache_form(_QUESTION_ID, form)
    if case == "reaction":
        stub_app.interactions.react_error = FormReactionRequestError("the values do not fit")
    if case == "handler":
        stub_app.interactions.react_error = RuntimeError("handler blew up")
    data = (
        {"tier": "g"} if case == "no marker" else {"tai42_event": "field_changed", "tai42_field": "tier", "tier": "g"}
    )
    request, _, _ = _request({"action": "data_exchange", "flow_token": token, "screen": "SCREEN_A", "data": data})
    await flow_handler(request)
    lines = [record.getMessage() for record in caplog.records if record.name.startswith("tai42_channel_whatsapp")]
    assert any(named in line for line in lines)
    # The whole log, its tracebacks included.
    assert WA_ID not in caplog.text
    assert token not in caplog.text


@pytest.mark.parametrize(
    ("event", "named"),
    [
        ({"tai42_event": "field_changed", "tai42_field": "tier"}, "{'kind': 'field_changed', 'field': 'tier'}"),
        ({"tai42_event": "submitted"}, "{'kind': 'submitted'}"),
    ],
    ids=["a changed field", "a submit"],
)
async def test_the_log_of_a_refused_reaction_names_the_event_and_the_kind_and_not_the_value(
    flow_env,
    flow_handler,
    stub_app: _StubApp,
    fake_redis: FakeRedis,
    caplog: pytest.LogCaptureFixture,
    event: dict[str, str],
    named: str,
):
    caplog.set_level(logging.DEBUG)
    reactions = {"field_changed": ["tier"], "submitted": True}
    await cache_form(_QUESTION_ID, dataclasses.replace(_reacting_form(_SCHEMA, None), reactions=reactions))
    refusal = FormReactionRequestError("reaction values do not fit: 'typed-by-a-person' is not of type 'integer'")
    refusal.__cause__ = ValueError("typed-by-a-person")
    stub_app.interactions.react_error = refusal
    data = {**event, "tier": "g", "total": "typed-by-a-person"}
    request, _, _ = _request(
        {"action": "data_exchange", "flow_token": ask_token(_QUESTION_ID), "screen": "SCREEN_A", "data": data}
    )
    await flow_handler(request)
    assert f"{_QUESTION_ID}: the reaction to {named} failed: FormReactionRequestError" in caplog.text
    assert "typed-by-a-person" not in caplog.text


async def test_a_failed_read_of_the_notice_does_not_carry_the_refusal(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    await _seed(fake_redis)
    stub_app.interactions.react_error = FormReactionRequestError("'typed-by-a-person' is not of type 'integer'")
    monkeypatch.setattr(stub_app.conversations, "reply_texts", AsyncMock(side_effect=RuntimeError("no store")))
    data = {"tai42_event": "field_changed", "tai42_field": "tier", "tier": "g"}
    request, _, _ = _request(
        {"action": "data_exchange", "flow_token": ask_token(_QUESTION_ID), "screen": "SCREEN_A", "data": data}
    )

    with pytest.raises(RuntimeError, match="no store") as failed:
        await flow_handler(request)

    assert "typed-by-a-person" not in "".join(traceback.format_exception(failed.value))


async def test_a_handler_failure_is_told_and_left_to_the_platform_s_log(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, caplog: pytest.LogCaptureFixture
):
    await _seed(fake_redis)
    stub_app.interactions.react_error = FormReactionHandlerError("'typed-by-a-person' is not of type 'integer'")
    data = {"tai42_event": "field_changed", "tai42_field": "tier", "tier": "g"}
    request, aes_key, iv = _request(
        {"action": "data_exchange", "flow_token": ask_token(_QUESTION_ID), "screen": "SCREEN_A", "data": data}
    )
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["error_message"]
    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


async def test_field_changed_routes_to_react_and_applies_the_update(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed(fake_redis)
    stub = stub_app.interactions
    stub.react_result = {"options": {"tier": [{"value": "g", "label": "Gold"}]}, "display": {}}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "field_changed", "tai42_field": "tier", "tier": "g", "level": "5"},
    }
    request, aes_key, iv = _request(payload)
    response = await flow_handler(request)

    call = stub.react_calls[-1]
    assert call["interaction_id"] == _QUESTION_ID
    assert call["event"] == FieldChangedEvent(field="tier")
    # The number field was coerced; the markers were stripped from the partial values.
    assert call["partial_values"] == {"tier": "g", "level": 5}
    out = _decrypt_response(response, aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["tier__ds"] == [{"id": "g", "title": "Gold"}]


async def test_a_field_changed_answer_is_the_screens_whole_data_with_the_update_applied(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed(fake_redis)
    stub_app.interactions.react_result = {"options": {"tier": [{"value": "g", "label": "Gold"}]}}
    screen_data = {
        "tier__init": "",
        "tier__ds": [{"id": "g", "title": "g"}, {"id": "s", "title": "s"}],
        "level__init": "",
        "level__err": "",
        "total__init": "preset",
        "total__err": "",
    }
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {
            "tai42_event": "field_changed",
            "tai42_field": "tier",
            "tier": "g",
            "level": "5",
            "total": "typed",
            **screen_data,
        },
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out == {
        "screen": "SCREEN_A",
        "data": {
            **screen_data,
            "tier__init": "g",
            "tier__ds": [{"id": "g", "title": "Gold"}],
            "level__init": "5",
            "total__init": "typed",
        },
    }


async def test_a_failed_reaction_keeps_the_screens_whole_data(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed(fake_redis)
    stub_app.interactions.react_error = RuntimeError("handler blew up")
    screen_data = {"tier__init": "", "tier__ds": [{"id": "g", "title": "g"}], "level__init": "", "total__init": ""}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "field_changed", "tai42_field": "tier", "tier": "g", **screen_data},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"] == {
        **screen_data,
        "tier__init": "g",
        "error_message": "Sorry, this form could not be updated right now. Please try again.",
    }


async def test_reaction_option_second_line_rides_the_data_source(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # A reaction that replaces a field's choices mid-form carries each option's second line into
    # the data-source ``description`` exactly as the publish path does.
    await _seed(fake_redis)
    stub = stub_app.interactions
    stub.react_result = {
        "options": {"tier": [{"value": "g", "label": "Gold", "description": "2 hours, 50"}, {"value": "s"}]}
    }
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "field_changed", "tai42_field": "tier", "tier": "g", "level": "5"},
    }
    request, aes_key, iv = _request(payload)
    response = await flow_handler(request)

    out = _decrypt_response(response, aes_key, iv)
    assert out["data"]["tier__ds"] == [
        {"id": "g", "title": "Gold", "description": "2 hours, 50"},
        {"id": "s", "title": "s"},
    ]


async def test_reaction_option_second_line_folds_onto_a_chip_title(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # A reaction that replaces a chips field's choices folds each option's second line onto the chip
    # title (a ChipsSelector item has no description slot) — the row carries no ``description``.
    schema = {
        "type": "object",
        "properties": {
            "tier": {"type": "string", "enum": ["g", "s", "b"], "control": "chips"},
            "level": {"type": "integer"},
        },
    }
    await cache_form(_QUESTION_ID, _reacting_form(schema, None))
    stub_app.interactions.react_result = {
        "options": {"tier": [{"value": "g", "label": "Gold", "description": "2 hours, 50"}, {"value": "s"}]}
    }
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "field_changed", "tai42_field": "level", "level": "5"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["tier__ds"] == [{"id": "g", "title": "Gold \u2014 2 hours, 50"}, {"id": "s", "title": "s"}]


async def test_reaction_option_description_over_cap_surfaces_the_vendor_error(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, caplog
):
    # A reaction whose replaced option carries a second line past Meta's 300-character cap cannot be
    # rendered: the open screen gets the vendor error surface and the failure is logged — never a 5xx.
    await _seed(fake_redis)
    stub_app.interactions.react_result = {
        "options": {"tier": [{"value": "g", "label": "Gold", "description": "d" * 301}]}
    }
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "field_changed", "tai42_field": "tier", "tier": "g", "level": "5"},
    }
    request, aes_key, iv = _request(payload)
    response = await flow_handler(request)
    assert response.status_code == 200
    out = _decrypt_response(response, aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert "could not be updated" in out["data"]["error_message"]
    assert any(record.exc_info and _QUESTION_ID in record.getMessage() for record in caplog.records)


_GIVEN = "typed-by-a-person"


@pytest.mark.parametrize(
    ("due", "update", "rule"),
    [
        (
            {"enum": ["a", "b"]},
            {"options": {"due": [{"value": _GIVEN, "label": _GIVEN, "description": _GIVEN * 18}]}},
            "option description is 306 characters",
        ),
        ({"format": "date"}, {"values": {"due": _GIVEN}}, "must be a 'YYYY-MM-DD' string"),
        ({"format": "date-time"}, {"values": {"due": _GIVEN}}, "is not a date and time"),
    ],
    ids=["an option's second line", "a date", "a date and time"],
)
async def test_the_log_of_an_update_names_the_field_and_the_rule_and_not_the_value(
    flow_env,
    flow_handler,
    stub_app: _StubApp,
    fake_redis: FakeRedis,
    caplog: pytest.LogCaptureFixture,
    due: dict[str, Any],
    update: dict[str, Any],
    rule: str,
):
    schema = {"type": "object", "properties": {"note": {"type": "string"}, "due": {"type": "string", **due}}}
    await cache_form(_QUESTION_ID, _reacting_form(split_schema(schema, (), "Asia/Jerusalem"), None, choices=["due"]))
    stub_app.interactions.react_result = update
    request, aes_key, iv = _request(
        {
            "action": "data_exchange",
            "flow_token": ask_token(_QUESTION_ID),
            "screen": "SCREEN_A",
            "data": {"tai42_event": "field_changed", "tai42_field": "note", "note": "hi"},
        }
    )
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert "could not be updated" in out["data"]["error_message"]
    assert "'due'" in caplog.text
    assert rule in caplog.text
    assert _GIVEN not in caplog.text


async def test_reaction_chips_option_list_past_meta_max_surfaces_the_vendor_error(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, caplog
):
    # A reaction that replaces a chips field's choices with 21 options cannot be drawn by a
    # ChipsSelector: the open screen gets the vendor error surface and the failure is logged.
    await cache_form(_QUESTION_ID, _reacting_form(_CHIPS_SCHEMA, None, choices=["pick"]))
    stub_app.interactions.react_result = {"options": {"pick": [{"value": f"v{n}"} for n in range(21)]}}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "field_changed", "tai42_field": "note", "note": "hi"},
    }
    request, aes_key, iv = _request(payload)
    response = await flow_handler(request)
    assert response.status_code == 200
    out = _decrypt_response(response, aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert "could not be updated" in out["data"]["error_message"]
    assert "pick__ds" not in out["data"]
    assert any(record.exc_info and _QUESTION_ID in record.getMessage() for record in caplog.records)


async def test_submit_with_no_errors_completes_the_flow(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed(fake_redis)
    stub = stub_app.interactions
    stub.react_result = {"values": {"total": "42"}}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "submitted", "tier": "g"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SUCCESS"
    params = out["data"]["extension_message_response"]["params"]
    assert params["flow_token"] == ask_token(_QUESTION_ID)
    # Keyed by the human-readable completion labels; the submit reaction's value is folded in.
    assert params["tier"] == "g"
    assert params["total"] == "42"


async def test_submit_with_errors_keeps_the_form_open(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed(fake_redis)
    stub = stub_app.interactions
    stub.react_result = {"errors": {"tier": "not available"}}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "submitted", "tier": "g"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert "tier: not available" in out["data"]["error_message"]


async def test_react_failure_surfaces_the_vendor_error_notice(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed(fake_redis)
    stub = stub_app.interactions
    stub.react_error = RuntimeError("handler blew up")
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "field_changed", "tai42_field": "tier", "tier": "g"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert "could not be updated" in out["data"]["error_message"]


async def test_missing_event_marker_surfaces_the_error_notice(flow_env, flow_handler, fake_redis: FakeRedis):
    await _seed(fake_redis)
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tier": "g"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert "error_message" in out["data"]


async def test_page_advance_moves_to_the_next_screen_with_collected_values(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    pages = [
        {
            "title": "First",
            "elements": [{"kind": "field", "name": "tier"}, {"kind": "field", "name": "level"}],
            "kind": "input",
        },
        {"title": "Second", "elements": [{"kind": "field", "name": "total"}], "kind": "input"},
    ]
    await _seed(fake_redis, pages=pages)
    stub = stub_app.interactions
    stub.react_result = {}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "page_advanced", "tai42_page": "First", "tier": "g", "level": "5"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    # The collected values ride forward as their __val carriers.
    assert out["data"]["tier__val"] == "g"
    assert out["data"]["level__val"] == "5"


async def test_page_advance_answers_the_next_screens_display_slots(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # The next screen's data is whole: a later slot whose block carries no content reads empty, and
    # this screen's own slot is not the next screen's.
    pages = [
        {
            "title": "First",
            "elements": [
                {"kind": "body", "slot": "a"},
                {"kind": "field", "name": "tier"},
                {"kind": "field", "name": "level"},
            ],
            "kind": "input",
        },
        {
            "title": "Second",
            "elements": [{"kind": "body", "slot": "b"}, {"kind": "field", "name": "total"}],
            "kind": "input",
        },
    ]
    await _seed(fake_redis, pages=pages)
    stub_app.interactions.react_result = {}
    entry_data = build_flow_data(_SCHEMA, None, None, pages)
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {**entry_data, "tai42_event": "page_advanced", "tai42_page": "First", "tier": "g", "level": "5"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["slot_b"] == ""
    assert "slot_a" not in out["data"]


_START_PAGES = [
    {
        "title": "First",
        "elements": [
            {"kind": "body", "slot": "a", "text": "A: 0"},
            {"kind": "field", "name": "tier"},
            {"kind": "field", "name": "level"},
        ],
        "kind": "input",
    },
    {
        "title": "Second",
        "elements": [{"kind": "body", "slot": "b", "text": "B: 0"}, {"kind": "field", "name": "total"}],
        "kind": "input",
    },
]


@pytest.mark.parametrize(
    ("react_result", "expected"),
    [({}, "B: 0"), ({"display": {"b": "B: 5"}}, "B: 5")],
    ids=["start-value", "display-update-replaces"],
)
async def test_page_advance_carries_the_next_slots_start_value_under_the_update(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, react_result: dict, expected: str
):
    # The request carries the screen data the send started the form with; the next page's slot starts
    # as its block's own text, and the advance reaction's ``display`` update replaces it.
    await _seed(fake_redis, pages=_START_PAGES)
    stub_app.interactions.react_result = react_result
    entry_data = build_flow_data(_SCHEMA, None, None, _START_PAGES)
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {**entry_data, "tai42_event": "page_advanced", "tai42_page": "First", "tier": "g", "level": "5"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert out["data"]["slot_b"] == expected
    assert "slot_a" not in out["data"]


@pytest.mark.parametrize(
    ("react_result", "expected"),
    [({}, "A: 0"), ({"display": {"a": "A: 7"}}, "A: 7"), ({"display": {"a": None}}, "A: 0")],
    ids=["start-value", "display-update-replaces", "null-shows-the-block-own-text"],
)
async def test_staying_on_the_screen_keeps_the_slots_start_value_until_an_update(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, react_result: dict, expected: str
):
    # A field change keeps the person on the screen with its whole data: the slot's start value the
    # send carried stays, and a ``display`` update replaces it.
    await _seed(fake_redis, pages=_START_PAGES)
    stub_app.interactions.react_result = react_result
    entry_data = build_flow_data(_SCHEMA, None, None, _START_PAGES)
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {**entry_data, "tai42_event": "field_changed", "tai42_field": "tier", "tier": "g"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["slot_a"] == expected


async def test_missing_app_secret_is_a_loud_500(flow_handler, fake_redis: FakeRedis, no_whatsapp_env):
    request, _, _ = _request({"action": "ping"}, sign=False)
    response = await flow_handler(request)
    assert response.status_code == 500


async def test_registered_public_key_matches_the_private_key():
    # The derived public key the provisioning step registers is the private key's own public key.
    from tai42_channel_whatsapp.flow_crypto import public_key_pem

    expected = (
        _KEY.public_key()
        .public_bytes(encoding=serialization.Encoding.PEM, format=serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    assert public_key_pem(_KEY) == expected


async def test_oversize_body_is_413(flow_env, flow_handler, fake_redis: FakeRedis):
    request, _, _ = _request({"action": "ping"}, body_override=b"x" * (ENDPOINT_BODY_MAX_BYTES + 1))
    response = await flow_handler(request)
    assert response.status_code == 413


def _ping_of_size(size: int) -> dict[str, Any]:
    payload = {"action": "ping", "pad": ""}
    payload["pad"] = "x" * (size - len(json.dumps(payload)))
    return payload


async def test_the_largest_readable_request_is_the_plaintext_maximum_of_the_body_cap(
    flow_env, flow_handler, fake_redis: FakeRedis
):
    largest = request_plaintext_max_bytes(ENDPOINT_BODY_MAX_BYTES)
    request, aes_key, iv = _request(_ping_of_size(largest))
    assert _decrypt_response(await flow_handler(request), aes_key, iv) == {"data": {"status": "active"}}
    request, _, _ = _request(_ping_of_size(largest + 1))
    assert (await flow_handler(request)).status_code == 413


def _first_page_picture_pages(src: str) -> list[dict[str, Any]]:
    return [
        {
            "title": "First",
            "elements": [
                {"kind": "image", "slot": "preview", "src": src},
                {"kind": "field", "name": "tier"},
                {"kind": "field", "name": "total"},
            ],
            "kind": "input",
        },
        {"title": "Second", "elements": [{"kind": "field", "name": "level"}], "kind": "input"},
    ]


async def test_a_footer_carrying_answers_beside_screen_data_at_the_budget_reaches_the_endpoint(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # The form is sent with screen data of exactly the budget; its footer echoes that data beside the
    # wrapper, the markers and 60 000 bytes of answers, and the endpoint still reads it.
    budget = echoed_screen_data_max_bytes()
    unfilled = len(
        json.dumps(build_flow_data(_SCHEMA, None, None, _first_page_picture_pages("")), separators=(",", ":"))
    )
    pages = _first_page_picture_pages("A" * (budget - unfilled))
    sent = build_flow_data(_SCHEMA, None, None, pages)
    assert len(json.dumps(sent, separators=(",", ":"))) == budget
    reactions = {"field_changed": ["tier"], "page_advanced": ["First", "Second"], "submitted": True, "choices": []}
    form = EndpointForm(
        schema=_SCHEMA,
        pages=pages_without_picture_content(pages),
        reactions=reactions,
        option_fields=[],
        invalid={},
        required={},
    )
    await cache_form(_QUESTION_ID, form)
    stub_app.interactions.react_result = {}
    screens = build_form_flow(_SCHEMA, pages, set(), reactions)[0]["screens"]
    footer = phone_footer_payload(screens[0], {"tier": "g", "total": "t" * 60_000}, sent)
    payload = {
        "version": "3.0",
        "action": "data_exchange",
        "screen": "SCREEN_A",
        "flow_token": ask_token(_QUESTION_ID),
        "data": footer,
    }
    request, aes_key, iv = _request(payload)
    response = await flow_handler(request)
    assert response.status_code == 200
    out = _decrypt_response(response, aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert out["data"]["total__val"] == "t" * 60_000


async def test_a_clean_submit_on_a_picture_slot_form_completes_whatever_the_answers_size(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # The completion answer is echoed by no footer, so it is not held to the screen-data budget.
    await _seed(fake_redis, pages=_picture_slot_pages("preview"))
    stub_app.interactions.react_result = {}
    long_text = "x" * (echoed_screen_data_max_bytes() + 10_000)
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "submitted", "tier": "g", "total": long_text},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SUCCESS"
    assert out["data"]["extension_message_response"]["params"]["total"] == long_text


async def test_unreadable_private_key_is_a_loud_500(
    flow_handler, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("CHANNEL_WHATSAPP_APP_SECRET", APP_SECRET)
    monkeypatch.setenv("CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY", "not a real key")
    monkeypatch.setenv("CHANNEL_WHATSAPP_REDIS_URL", "redis://test/0")
    reset_all_settings()
    try:
        request, _, _ = _request({"action": "ping"})
        response = await flow_handler(request)
        assert response.status_code == 500
    finally:
        reset_all_settings()


async def test_non_object_envelope_is_421(flow_env, flow_handler, fake_redis: FakeRedis):
    request, _, _ = _request({"action": "ping"}, body_override=b"[1, 2, 3]")
    response = await flow_handler(request)
    assert response.status_code == 421


async def test_unexpected_action_is_a_benign_no_op(flow_env, flow_handler, fake_redis: FakeRedis):
    request, aes_key, iv = _request({"action": "BOGUS", "screen": "SCREEN_A"})
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out == {"screen": "SCREEN_A", "data": {}}


async def test_page_advance_on_the_last_screen_stays_put(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed(fake_redis)  # single-page form: SCREEN_A is terminal
    stub_app.interactions.react_result = {}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "page_advanced", "tai42_page": "Form", "tier": "g"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"


async def test_display_slot_update_fills_the_slot_data_key(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    pages = [
        {
            "title": "Form",
            "elements": [
                {"kind": "body", "slot": "summary"},
                {"kind": "field", "name": "tier"},
                {"kind": "field", "name": "level"},
                {"kind": "field", "name": "total"},
            ],
            "kind": "input",
        }
    ]
    await _seed(fake_redis, pages=pages)
    stub_app.interactions.react_result = {"display": {"summary": "Total: 42"}}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "field_changed", "tai42_field": "tier", "tier": "g"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["slot_summary"] == "Total: 42"


@pytest.mark.parametrize(
    ("display", "expected"),
    [
        ({"summary": None, "preview": None}, ("", "")),
        ({"summary": 42, "preview": None}, ("42", "")),
        ({"summary": 10.0, "preview": None}, ("10", "")),
        ({"summary": 10.5, "preview": None}, ("10.5", "")),
        ({"summary": True, "preview": None}, ("true", "")),
        ({"summary": False, "preview": None}, ("false", "")),
    ],
    ids=[
        "null-leaves-the-slots-empty",
        "a-number-is-drawn-as-text",
        "a-whole-float-reads-as-an-integer",
        "a-float-reads-as-json",
        "true-reads-as-json",
        "false-reads-as-json",
    ],
)
async def test_display_slot_update_writes_text_the_slot_data_declares(
    flow_env,
    flow_handler,
    stub_app: _StubApp,
    fake_redis: FakeRedis,
    display: dict[str, Any],
    expected: tuple[str, str],
):
    # A slot's screen data is declared a string: a null leaves a block with no own content empty
    # (an image shows its alt text), and a number or boolean is written as its JSON text, the text
    # the widget and the hosted page show for the same value.
    pages = [
        {
            "title": "Form",
            "elements": [
                {"kind": "body", "slot": "summary"},
                {"kind": "image", "slot": "preview", "alt": "Preview"},
                {"kind": "field", "name": "tier"},
                {"kind": "field", "name": "level"},
                {"kind": "field", "name": "total"},
            ],
            "kind": "input",
        }
    ]
    await _seed(fake_redis, pages=pages)
    stub_app.interactions.react_result = {"display": display}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "field_changed", "tai42_field": "tier", "tier": "g"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert (out["data"]["slot_summary"], out["data"]["slot_preview"]) == expected


async def test_missing_private_key_is_a_loud_500(flow_handler, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_WHATSAPP_APP_SECRET", APP_SECRET)
    monkeypatch.delenv("CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY", raising=False)
    monkeypatch.setenv("CHANNEL_WHATSAPP_REDIS_URL", "redis://test/0")
    reset_all_settings()
    try:
        request, _, _ = _request({"action": "ping"})
        assert (await flow_handler(request)).status_code == 500
    finally:
        reset_all_settings()


async def test_data_exchange_without_flow_token_is_427(flow_env, flow_handler, fake_redis: FakeRedis):
    request, _, _ = _request({"action": "data_exchange", "screen": "SCREEN_A", "data": {"tai42_event": "submitted"}})
    assert (await flow_handler(request)).status_code == 427


async def test_field_changed_values_update_sets_the_field_init(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed(fake_redis)
    stub_app.interactions.react_result = {"values": {"level": 7}, "options": {"tier": [{"value": "g"}]}}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "field_changed", "tai42_field": "tier", "tier": "g"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["level__init"] == "7"
    # An option with no label falls back to its value for the title.
    assert out["data"]["tier__ds"] == [{"id": "g", "title": "g"}]


_CHIPS_SCHEMA = {
    "type": "object",
    "properties": {
        "pick": {"type": "string", "enum": ["a", "b", "c"], "control": "chips"},
        "note": {"type": "string"},
    },
    "required": ["pick"],
}


async def test_page_advance_carries_a_single_pick_chips_val_as_a_one_element_list(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # A single-pick chips field's data carrier is ARRAY-typed (``max-selected-items: 1``), so its
    # forwarded ``__val`` on a page advance must be a one-element LIST, not a scalar string — a scalar
    # would mismatch the published ChipsSelector's array carrier and fail the advance.
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "pick"}], "kind": "input"},
        {"title": "Second", "elements": [{"kind": "field", "name": "note"}], "kind": "input"},
    ]
    await cache_form(_QUESTION_ID, _reacting_form(_CHIPS_SCHEMA, pages))
    stub_app.interactions.react_result = {}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "page_advanced", "tai42_page": "First", "pick": ["b"]},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert out["data"]["pick__val"] == ["b"]


async def test_reaction_values_set_a_single_pick_chips_init_as_a_one_element_list(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # A reaction that SETS a single-pick chips field emits its ``__init`` as a one-element list too,
    # so the ChipsSelector's array carrier is fed the shape it expects (not a scalar).
    await cache_form(_QUESTION_ID, _reacting_form(_CHIPS_SCHEMA, None))
    stub_app.interactions.react_result = {"values": {"pick": "c"}}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "field_changed", "tai42_field": "note", "note": "hi"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["pick__init"] == ["c"]


_CLEAR_SCHEMA = {
    "type": "object",
    "properties": {
        "note": {"type": "string"},
        "pick": {"type": "string", "enum": ["a", "b", "c"], "control": "chips"},
        "agree": {"type": "boolean"},
        "day": {"type": "string", "format": "date"},
    },
}


@pytest.mark.parametrize(("field", "empty"), [("note", ""), ("pick", []), ("agree", False), ("day", "")])
async def test_a_field_changed_reaction_clearing_a_field_sets_its_init_to_the_empty_value(
    field: str, empty: object, flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await cache_form(_QUESTION_ID, _reacting_form(_CLEAR_SCHEMA, None))
    stub_app.interactions.react_result = {"values": {field: None}}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {
            "tai42_event": "field_changed",
            "tai42_field": "note",
            "note": "hi",
            "pick": ["b"],
            "agree": True,
            "day": "2026-05-01",
        },
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert out["data"][f"{field}__init"] == empty


async def test_a_submitted_reaction_clearing_a_filled_optional_field_completes_without_it(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed(fake_redis)
    stub_app.interactions.react_result = {"values": {"total": None}}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "submitted", "tier": "g", "total": "42"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SUCCESS"
    assert out["data"]["extension_message_response"]["params"] == {"flow_token": ask_token(_QUESTION_ID), "tier": "g"}


async def test_page_advance_applies_reaction_options_and_defaults_unfilled_val(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "tier"}], "kind": "input"},
        {
            "title": "Second",
            "elements": [{"kind": "field", "name": "level"}, {"kind": "field", "name": "total"}],
            "kind": "input",
        },
    ]
    await _seed(fake_redis, pages=pages)
    stub_app.interactions.react_result = {"options": {"tier": [{"value": "s", "label": "Silver"}]}}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "page_advanced", "tai42_page": "First", "tier": "s"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert out["data"]["tier__ds"] == [{"id": "s", "title": "Silver"}]


_REPLACED_LIST_SCHEMA = {
    "type": "object",
    "properties": {
        "plan": {"type": "string", "enum": ["basic", "pro", "max"]},
        "extras": {"type": "array", "items": {"type": "string", "enum": ["a", "b", "c"]}},
        "note": {"type": "string"},
    },
}


async def _replaced_list_answer(
    flow_handler, stub_app: _StubApp, react_result: dict[str, Any], data: dict[str, Any], pages=None
) -> dict[str, Any]:
    form = _reacting_form(_REPLACED_LIST_SCHEMA, pages)
    await cache_form(_QUESTION_ID, form)
    stub_app.interactions.react_result = react_result
    payload = {"action": "data_exchange", "flow_token": ask_token(_QUESTION_ID), "screen": "SCREEN_A", "data": data}
    request, aes_key, iv = _request(payload)
    return _decrypt_response(await flow_handler(request), aes_key, iv)


async def test_a_reaction_replacing_a_list_drops_a_single_pick_it_no_longer_offers(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    out = await _replaced_list_answer(
        flow_handler,
        stub_app,
        {"options": {"plan": [{"value": "pro"}, {"value": "max"}]}},
        {"tai42_event": "field_changed", "tai42_field": "note", "plan": "basic", "note": "hi"},
    )
    assert out["data"]["plan__ds"] == [{"id": "pro", "title": "pro"}, {"id": "max", "title": "max"}]
    assert out["data"]["plan__init"] == ""
    assert out["data"]["note__init"] == "hi"


async def test_a_reaction_replacing_a_list_keeps_the_multi_entries_it_still_offers(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    out = await _replaced_list_answer(
        flow_handler,
        stub_app,
        {"options": {"extras": [{"value": "b"}, {"value": "c"}], "plan": [{"value": "basic"}]}},
        {"tai42_event": "field_changed", "tai42_field": "note", "plan": "basic", "extras": ["a", "b"]},
    )
    assert out["data"]["extras__init"] == ["b"]
    assert out["data"]["plan__init"] == "basic"


async def test_a_reaction_value_lays_over_its_replaced_list_unfiltered(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    out = await _replaced_list_answer(
        flow_handler,
        stub_app,
        {
            "options": {"plan": [{"value": "pro"}], "extras": [{"value": "c"}]},
            "values": {"plan": "max", "extras": ["a"]},
        },
        {"tai42_event": "field_changed", "tai42_field": "note", "plan": "basic", "extras": ["b"]},
    )
    assert out["data"]["plan__init"] == "max"
    assert out["data"]["extras__init"] == ["a"]


async def test_a_page_advance_replacing_lists_drops_the_collected_and_the_later_picks_they_no_longer_offer(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # The collected pick rides forward as its ``__val``; the later field's pick is the ``__init``
    # carrier the send started it with.
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "plan"}], "kind": "input"},
        {
            "title": "Second",
            "elements": [{"kind": "field", "name": "extras"}, {"kind": "field", "name": "note"}],
            "kind": "input",
        },
    ]
    out = await _replaced_list_answer(
        flow_handler,
        stub_app,
        {"options": {"plan": [{"value": "pro"}], "extras": [{"value": "b"}, {"value": "c"}]}},
        {"tai42_event": "page_advanced", "tai42_page": "First", "plan": "basic", "extras__init": ["a", "c"]},
        pages,
    )
    assert out["screen"] == "SCREEN_B"
    assert out["data"]["plan__val"] == ""
    assert out["data"]["extras__init"] == ["c"]


async def test_a_submit_reaction_replacing_a_list_completes_without_the_pick_it_no_longer_offers(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    out = await _replaced_list_answer(
        flow_handler,
        stub_app,
        {"options": {"plan": [{"value": "pro"}], "extras": [{"value": "b"}]}},
        {"tai42_event": "submitted", "plan": "basic", "extras": ["a", "b"], "note": "hi"},
    )
    assert out["screen"] == "SUCCESS"
    assert out["data"]["extension_message_response"]["params"] == {
        "flow_token": ask_token(_QUESTION_ID),
        "extras": ["b"],
        "note": "hi",
    }


_DEMANDING_SCHEMA = {
    "type": "object",
    "properties": {
        "plan": {"type": "string", "enum": ["basic", "pro", "max"], "title": "Plan"},
        "extras": {
            "type": "array",
            "items": {"type": "string", "enum": ["a", "b", "c"]},
            "minItems": 2,
            "title": "Extras",
        },
        "note": {"type": "string"},
    },
    "required": ["plan", "extras"],
}


class _JudgingInteractions(_StubInteractions):
    """A shape check that judges the values it is given: a demanded field left out is REQUIRED,
    an ``extras`` under two entries is MIN_ITEMS."""

    def form_shape_errors(
        self,
        question: QuestionFormat,
        values: Mapping[str, Any],
        *,
        fields: Collection[str] | None = None,
        partial: bool = False,
    ) -> list[FormShapeError]:
        self.shape_calls.append({"values": dict(values), "fields": fields, "partial": partial})
        errors = []
        for name in ("plan", "extras"):
            if fields is not None and name not in fields:
                continue
            if name not in values:
                if not partial:
                    errors.append(_shape_error(name, FormShapeKind.REQUIRED))
            elif name == "extras" and len(values[name]) < 2:
                errors.append(_shape_error(name, FormShapeKind.MIN_ITEMS, minItems=2))
        return errors


async def _demanding_answer(
    flow_handler, stub_app: _StubApp, react_result: dict[str, Any], data: dict[str, Any], pages=None
) -> dict[str, Any]:
    form = dataclasses.replace(
        _reacting_form(_DEMANDING_SCHEMA, pages), required={"plan": "Choose a plan", "extras": "Choose two extras"}
    )
    await cache_form(_QUESTION_ID, form)
    stub_app.interactions = _JudgingInteractions()
    stub_app.interactions.react_result = react_result
    payload = {"action": "data_exchange", "flow_token": ask_token(_QUESTION_ID), "screen": "SCREEN_A", "data": data}
    request, aes_key, iv = _request(payload)
    return _decrypt_response(await flow_handler(request), aes_key, iv)


async def test_a_submit_reaction_dropping_a_required_pick_keeps_the_form_with_the_required_sentence(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    out = await _demanding_answer(
        flow_handler,
        stub_app,
        {"options": {"plan": [{"value": "pro"}, {"value": "max"}]}},
        {"tai42_event": "submitted", "plan": "basic", "extras": ["a", "b"], "note": "hi"},
    )
    assert out["screen"] == "SCREEN_A"
    assert "extension_message_response" not in out["data"]
    assert out["data"]["plan__ds"] == [{"id": "pro", "title": "pro"}, {"id": "max", "title": "max"}]
    assert out["data"]["plan__init"] == ""
    assert out["data"]["plan__err"] == "Choose a plan"
    assert out["data"]["error_message"] == f"{_REFUSED} Plan: Choose a plan"
    assert out["data"]["extras__init"] == ["a", "b"]


async def test_a_submit_reaction_dropping_a_multi_pick_under_its_min_items_keeps_the_form(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    out = await _demanding_answer(
        flow_handler,
        stub_app,
        {"options": {"extras": [{"value": "b"}, {"value": "c"}]}},
        {"tai42_event": "submitted", "plan": "pro", "extras": ["a", "b"]},
    )
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["extras__ds"] == [{"id": "b", "title": "b"}, {"id": "c", "title": "c"}]
    assert out["data"]["extras__init"] == ["b"]
    assert out["data"]["extras__err"] == "Choose more options"
    assert out["data"]["error_message"] == f"{_REFUSED} Extras: Choose at least 2 options"


async def test_a_submit_reaction_emptying_a_required_multi_pick_keeps_the_form_with_the_required_sentence(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # A multi pick its new list leaves empty is unfilled, as the person's own empty pick is.
    out = await _demanding_answer(
        flow_handler,
        stub_app,
        {"options": {"extras": [{"value": "c"}]}},
        {"tai42_event": "submitted", "plan": "pro", "extras": ["a", "b"]},
    )
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["extras__init"] == []
    assert out["data"]["extras__err"] == "Choose two extras"


async def test_a_submit_reaction_setting_a_newly_offered_value_completes(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    out = await _demanding_answer(
        flow_handler,
        stub_app,
        {"options": {"plan": [{"value": "pro"}]}, "values": {"plan": "pro"}},
        {"tai42_event": "submitted", "plan": "basic", "extras": ["a", "b"]},
    )
    assert out["screen"] == "SUCCESS"
    assert out["data"]["extension_message_response"]["params"] == {
        "flow_token": ask_token(_QUESTION_ID),
        "Plan": "pro",
        "Extras": ["a", "b"],
    }


async def test_a_page_advance_reaction_dropping_a_multi_pick_under_its_min_items_stays_on_the_screen(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "extras"}], "kind": "input"},
        {
            "title": "Second",
            "elements": [{"kind": "field", "name": "plan"}, {"kind": "field", "name": "note"}],
            "kind": "input",
        },
    ]
    out = await _demanding_answer(
        flow_handler,
        stub_app,
        {"options": {"extras": [{"value": "b"}, {"value": "c"}]}},
        {"tai42_event": "page_advanced", "tai42_page": "First", "extras": ["a", "b"]},
        pages,
    )
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["extras__init"] == ["b"]
    assert out["data"]["extras__err"] == "Choose more options"


async def test_a_page_advance_reaction_dropping_a_required_pick_stays_on_the_screen_with_the_required_sentence(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # The answer a reaction folded demands this screen's required fields: a withdrawn pick is missing.
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "plan"}], "kind": "input"},
        {
            "title": "Second",
            "elements": [{"kind": "field", "name": "extras"}, {"kind": "field", "name": "note"}],
            "kind": "input",
        },
    ]
    out = await _demanding_answer(
        flow_handler,
        stub_app,
        {"options": {"plan": [{"value": "pro"}]}},
        {"tai42_event": "page_advanced", "tai42_page": "First", "plan": "basic"},
        pages,
    )
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["plan__ds"] == [{"id": "pro", "title": "pro"}]
    assert out["data"]["plan__init"] == ""
    assert out["data"]["plan__err"] == "Choose a plan"
    assert out["data"]["error_message"] == f"{_REFUSED} Plan: Choose a plan"
    assert stub_app.interactions.shape_calls[-1] == {"values": {}, "fields": ["plan"], "partial": False}


async def test_a_page_advance_without_a_reaction_checks_the_screen_with_nothing_demanded(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # WhatsApp demands the screen's required controls itself; the person's own values are checked
    # for their shapes only, and the form moves on.
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "extras"}], "kind": "input"},
        {
            "title": "Second",
            "elements": [{"kind": "field", "name": "plan"}, {"kind": "field", "name": "note"}],
            "kind": "input",
        },
    ]
    form = dataclasses.replace(
        _reacting_form(_DEMANDING_SCHEMA, pages), reactions=None, required={"plan": "Choose a plan"}
    )
    await cache_form(_QUESTION_ID, form)
    stub_app.interactions = _JudgingInteractions()
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "page_advanced", "tai42_page": "First", "extras": ["a", "b"]},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert stub_app.interactions.shape_calls == [
        {"values": {"extras": ["a", "b"]}, "fields": ["extras"], "partial": True}
    ]


async def test_reaction_error_message_uses_the_field_title_not_the_key(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    schema = {
        "type": "object",
        "properties": {"level": {"type": "integer", "title": "Level"}},
        "required": ["level"],
    }
    await cache_form(_QUESTION_ID, _reacting_form(schema, None))
    stub_app.interactions.react_result = {"errors": {"level": "must be at least 1"}}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "submitted", "level": "0"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    # The recipient reads the human label the field renders, not the raw schema key.
    assert out["data"]["error_message"] == f"{_REFUSED} Level: must be at least 1"


async def test_reaction_error_message_falls_back_to_the_key_without_a_title(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    schema = {
        "type": "object",
        "properties": {"level": {"type": "integer"}},
        "required": ["level"],
    }
    await cache_form(_QUESTION_ID, _reacting_form(schema, None))
    stub_app.interactions.react_result = {"errors": {"level": "must be at least 1"}}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "submitted", "level": "0"},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    # No title: the field renders under its key, and so does its error.
    assert out["data"]["error_message"] == f"{_REFUSED} level: must be at least 1"


async def test_page_advance_forwards_a_merged_range_val_carrier(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # The merged range control on the first screen returns one object value under the START's key; the
    # next-screen response forwards it as the START's ``__val`` carrier and emits no carrier for the
    # merged-away END.
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start"},
            "note": {"type": "string"},
        },
    }
    pages = [
        {
            "title": "Dates",
            "elements": [{"kind": "field", "name": "start"}, {"kind": "field", "name": "end"}],
            "kind": "input",
        },
        {"title": "Note", "elements": [{"kind": "field", "name": "note"}], "kind": "input"},
    ]
    await cache_form(_QUESTION_ID, _reacting_form(schema, pages))
    stub_app.interactions.react_result = {}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {
            "tai42_event": "page_advanced",
            "tai42_page": "Dates",
            "start": {"start-date": "2026-05-01", "end-date": "2026-05-04"},
        },
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert out["data"]["start__val"] == {"start-date": "2026-05-01", "end-date": "2026-05-04"}
    assert "end__val" not in out["data"]


_DATES_SCHEMA = {
    "type": "object",
    "properties": {
        "start": {"type": "string", "format": "date"},
        "end": {"type": "string", "format": "date", "rangeStart": "start"},
        "note": {"type": "string"},
    },
}
_DATES_PAGES = [
    {
        "title": "Dates",
        "elements": [{"kind": "field", "name": "start"}, {"kind": "field", "name": "end"}],
        "kind": "input",
    },
    {"title": "Note", "elements": [{"kind": "field", "name": "note"}], "kind": "input"},
]


@pytest.mark.parametrize(
    ("carried", "values", "expected"),
    [
        # An unpicked end arrives as ``""`` and stays unpicked under the reaction's start.
        (
            {"start-date": "2026-04-01", "end-date": ""},
            {"start": "2026-05-01"},
            {"start-date": "2026-05-01", "end-date": ""},
        ),
        # The end the person picked is kept under the reaction's start.
        (
            {"start-date": "2026-04-01", "end-date": "2026-05-04"},
            {"start": "2026-05-01"},
            {"start-date": "2026-05-01", "end-date": "2026-05-04"},
        ),
        # A reaction on the END re-shapes the START's pair object.
        (
            {"start-date": "2026-04-01", "end-date": "2026-05-04"},
            {"end": "2026-05-09"},
            {"start-date": "2026-04-01", "end-date": "2026-05-09"},
        ),
        ({"start-date": "2026-04-01", "end-date": ""}, {"start": None}, {"start-date": "", "end-date": ""}),
        (
            {"start-date": "2026-04-01", "end-date": "2026-05-04"},
            {"end": None},
            {"start-date": "2026-04-01", "end-date": ""},
        ),
    ],
)
async def test_a_reaction_on_a_merged_range_member_reshapes_the_starts_pair_init(
    carried: dict, values: dict, expected: dict, flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await cache_form(_QUESTION_ID, _reacting_form(_DATES_SCHEMA, _DATES_PAGES))
    stub_app.interactions.react_result = {"values": values}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {"tai42_event": "field_changed", "tai42_field": "start", "start": carried},
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["start__init"] == expected
    assert "end__init" not in out["data"]


async def test_a_reaction_on_a_merged_range_member_keeps_the_other_end_in_the_advanced_val(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await cache_form(_QUESTION_ID, _reacting_form(_DATES_SCHEMA, _DATES_PAGES))
    stub_app.interactions.react_result = {"values": {"start": "2026-05-02"}}
    payload = {
        "action": "data_exchange",
        "flow_token": ask_token(_QUESTION_ID),
        "screen": "SCREEN_A",
        "data": {
            "tai42_event": "page_advanced",
            "tai42_page": "Dates",
            "start": {"start-date": "2026-05-01", "end-date": "2026-05-04"},
        },
    }
    request, aes_key, iv = _request(payload)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert out["data"]["start__val"] == {"start-date": "2026-05-02", "end-date": "2026-05-04"}
    assert "end__val" not in out["data"]
    assert "end__init" not in out["data"]


# --- the in-form shape check: a broken shape keeps the person on the screen ---------------

_SHAPE_QUESTION = "int-shape-1"
_SHAPE_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "title": "Name"},
        "email": {"type": "string", "format": "email", "title": "Email address"},
        "level": {"type": "integer", "minimum": 1, "title": "Level"},
        "note": {"type": "string", "pattern": "^[a-z]+$"},
    },
    "required": ["name", "email"],
}
_SHAPE_PAGES = [
    {
        "title": "Contact",
        "elements": [{"kind": "field", "name": "name"}, {"kind": "field", "name": "email"}],
        "kind": "input",
    },
    {
        "title": "Ratios",
        "elements": [{"kind": "field", "name": "level"}, {"kind": "field", "name": "note"}],
        "kind": "input",
    },
]


def _shape_error(field: str, kind: FormShapeKind, **params: Any) -> FormShapeError:
    return FormShapeError(field=field, kind=kind, params=params, message="the check's own sentence")


async def _seed_shaped(*, reactions: dict[str, Any] | None = None, invalid: dict[str, str] | None = None) -> None:
    await _seed_form(_SHAPE_QUESTION, _SHAPE_SCHEMA, _SHAPE_PAGES, reactions=reactions, invalid=invalid)


def _shape_exchange(
    data: dict[str, Any], *, screen: str = "SCREEN_A", question: str = _SHAPE_QUESTION, token: str | None = None
) -> dict[str, Any]:
    return {"action": "data_exchange", "flow_token": token or ask_token(question), "screen": screen, "data": data}


# The entry screen's whole data, as its footer carries it to the endpoint.
_CONTACT_DATA = {
    "name__init": "",
    "name__err": "",
    "email__init": "",
    "email__err": "",
    "level__init": "",
    "level__err": "",
    "note__init": "",
    "note__err": "",
}
_SHAPE_ADVANCE = {
    "tai42_event": "page_advanced",
    "tai42_page": "Contact",
    "name": "alice",
    "email": "dhdhdh",
    **_CONTACT_DATA,
}
# The second screen's whole data, as its footer carries it to the endpoint.
_RATIOS_DATA = {
    "level__init": "",
    "level__err": "",
    "note__init": "",
    "note__err": "",
    "name__val": "alice",
    "email__val": "alice@example.org",
}


async def test_a_step_with_a_bad_email_stays_on_the_screen_with_the_field_sentence(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_shaped()
    stub = stub_app.interactions
    stub.shape_errors = [_shape_error("email", FormShapeKind.FORMAT, format="email")]
    request, aes_key, iv = _request(_shape_exchange(_SHAPE_ADVANCE))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    # The answer is the screen's whole data: what the footer carried, each control's value as the
    # person left it, and the refusal's sentences.
    assert out == {
        "screen": "SCREEN_A",
        "data": {
            **_CONTACT_DATA,
            "name__init": "alice",
            "email__init": "dhdhdh",
            "email__err": "Use name@example.com",
            "error_message": f"{_REFUSED} Email address: Enter a valid email address",
        },
    }
    call = stub.shape_calls[-1]
    assert call["partial"] is True
    assert call["fields"] == ["name", "email"]
    assert call["values"] == {"name": "alice", "email": "dhdhdh"}
    assert call["question"].answer_format is AnswerFormat.FORM
    assert call["question"].format_payload["schema"] == _SHAPE_SCHEMA
    # No reaction is declared, so none runs.
    assert stub.react_calls == []


async def test_the_callers_sentence_wins_over_the_controls_own_text(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_shaped(invalid={"email": "Use your work address"})
    stub_app.interactions.shape_errors = [_shape_error("email", FormShapeKind.FORMAT, format="email")]
    request, aes_key, iv = _request(_shape_exchange(_SHAPE_ADVANCE))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["email__err"] == "Use your work address"
    assert out["data"]["error_message"] == f"{_REFUSED} Email address: Use your work address"


async def test_a_clean_step_advances_to_a_next_screen_built_from_the_payload(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_shaped()
    data = {**_SHAPE_ADVANCE, "email": "alice@example.org", "level__init": "3", "email__err": "Use name@example.com"}
    request, aes_key, iv = _request(_shape_exchange(data))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out == {
        "screen": "SCREEN_B",
        "data": {
            "level__init": "3",
            "level__err": "",
            "note__init": "",
            "note__err": "",
            "name__val": "alice",
            "email__val": "alice@example.org",
        },
    }
    assert stub_app.interactions.react_calls == []


async def test_a_submit_with_a_bad_minimum_refuses_on_the_screen(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_shaped()
    stub = stub_app.interactions
    stub.shape_errors = [_shape_error("level", FormShapeKind.MINIMUM, minimum=1)]
    data = {
        "tai42_event": "submitted",
        "level": "0",
        "note": "ok",
        "name": "alice",
        "email": "alice@example.org",
        **_RATIOS_DATA,
        "note__err": "Not in the expected form",
    }
    request, aes_key, iv = _request(_shape_exchange(data, screen="SCREEN_B"))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    # The earlier answers' carriers stay, each control keeps the person's value, and only the
    # failing field shows a sentence.
    assert out == {
        "screen": "SCREEN_B",
        "data": {
            **_RATIOS_DATA,
            "level__init": "0",
            "note__init": "ok",
            "level__err": "Too low",
            "note__err": "",
            "error_message": f"{_REFUSED} Level: Enter a number of at least 1",
        },
    }
    call = stub.shape_calls[-1]
    assert call["partial"] is False
    assert call["fields"] is None
    assert call["values"] == {"level": 0, "note": "ok", "name": "alice", "email": "alice@example.org"}


async def test_a_clean_submit_completes_without_any_reaction(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_shaped()
    data = {"tai42_event": "submitted", "level": "2", "note": "", "name": "alice", "email": "alice@example.org"}
    request, aes_key, iv = _request(_shape_exchange(data, screen="SCREEN_B"))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SUCCESS"
    # An empty optional text field is unfilled: neither checked nor sent.
    assert out["data"]["extension_message_response"]["params"] == {
        "flow_token": ask_token(_SHAPE_QUESTION),
        "Name": "alice",
        "Email address": "alice@example.org",
        "Level": 2,
    }
    assert stub_app.interactions.shape_calls[-1]["values"] == {
        "level": 2,
        "name": "alice",
        "email": "alice@example.org",
    }
    assert stub_app.interactions.react_calls == []


async def test_a_clean_submit_a_reaction_refuses_clears_the_screens_field_sentences(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_shaped(reactions={"submitted": True})
    stub_app.interactions.react_result = {"errors": {"level": "too high"}}
    data = {
        "tai42_event": "submitted",
        "level": "2",
        "note": "ok",
        "name": "alice",
        "email": "alice@example.org",
        **_RATIOS_DATA,
        "level__err": "Enter a number",
    }
    request, aes_key, iv = _request(_shape_exchange(data, screen="SCREEN_B"))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out == {
        "screen": "SCREEN_B",
        "data": {
            **_RATIOS_DATA,
            "level__init": "2",
            "note__init": "ok",
            "error_message": f"{_REFUSED} Level: too high",
        },
    }


async def test_a_declared_reaction_runs_only_after_a_clean_shape_check(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_shaped(reactions={"page_advanced": ["Contact"], "submitted": True})
    stub = stub_app.interactions
    stub.shape_errors = [_shape_error("email", FormShapeKind.FORMAT, format="email")]
    request, aes_key, iv = _request(_shape_exchange(_SHAPE_ADVANCE))
    _decrypt_response(await flow_handler(request), aes_key, iv)
    assert stub.react_calls == []
    stub.shape_errors = []
    request, aes_key, iv = _request(_shape_exchange({**_SHAPE_ADVANCE, "email": "alice@example.org"}))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert stub.react_calls[-1]["event"] == PageAdvancedEvent(page="Contact")
    data = {"tai42_event": "submitted", "level": "2", "name": "alice", "email": "alice@example.org"}
    request, aes_key, iv = _request(_shape_exchange(data, screen="SCREEN_B"))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SUCCESS"
    assert stub.react_calls[-1]["event"] == SubmittedEvent()


async def test_an_undeclared_page_advance_is_a_shape_check_only_advance(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_shaped(reactions={"page_advanced": ["Ratios"]})
    request, aes_key, iv = _request(_shape_exchange({**_SHAPE_ADVANCE, "email": "alice@example.org"}))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert stub_app.interactions.react_calls == []


async def test_a_picker_fed_per_send_is_never_refused_for_membership(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    schema = {"type": "object", "properties": {"slot": {"type": "string", "enum": ["9am"]}, "on": {"type": "string"}}}
    form = EndpointForm(schema=schema, pages=None, reactions=None, option_fields=["slot"], invalid={}, required={})
    await cache_form(_SHAPE_QUESTION, form)
    # The per-send list the picker drew replaced the schema enum; the door judges membership.
    stub_app.interactions.shape_errors = [_shape_error("slot", FormShapeKind.ENUM)]
    request, aes_key, iv = _request(_shape_exchange({"tai42_event": "submitted", "slot": "10am"}))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SUCCESS"


async def test_a_notify_form_resolves_its_sidecar_and_reads_its_sentences_from_the_payload(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    names = {"Name": "name", "Email address": "email", "Level": "level", "note": "note"}
    await cache_flow_form(
        "hash1", _SHAPE_SCHEMA, names, _SHAPE_PAGES, [], form_date_bounds(_SHAPE_SCHEMA, _SHAPE_PAGES)
    )
    token = notice_token("hash1")
    stub_app.interactions.shape_errors = [_shape_error("email", FormShapeKind.FORMAT, format="email")]
    data = {**_SHAPE_ADVANCE, "email__invalid": "Use your work address", "level__invalid": ""}
    request, aes_key, iv = _request(_shape_exchange(data, token=token))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["email__err"] == "Use your work address"
    stub_app.interactions.shape_errors = []
    data = {"tai42_event": "submitted", "level": "2", "name": "alice", "email": "a@b.co", "level__invalid": ""}
    request, aes_key, iv = _request(_shape_exchange(data, screen="SCREEN_B", token=token))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SUCCESS"
    assert out["data"]["extension_message_response"]["params"]["flow_token"] == token
    assert stub_app.interactions.react_calls == []


async def test_a_notify_token_with_no_sidecar_is_427(flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis):
    request, _, _ = _request(_shape_exchange(_SHAPE_ADVANCE, token="tai42-nf:missing:nonce"))
    response = await flow_handler(request)
    assert response.status_code == 427


# --- a merged range pair: one error object carries each end's sentence -------------------

_RANGE_QUESTION = "int-range-1"
_RANGE_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "title": "Name"},
        "start": {"type": "string", "format": "date", "title": "From"},
        "end": {"type": "string", "format": "date", "rangeStart": "start", "minDays": 2, "title": "To"},
        "note": {"type": "string", "pattern": "^[a-z]+$"},
    },
}
_RANGE_FIRST = [
    {
        "title": "Dates",
        "elements": [
            {"kind": "field", "name": "name"},
            {"kind": "field", "name": "start"},
            {"kind": "field", "name": "end"},
        ],
        "kind": "input",
    },
    {"title": "Notes", "elements": [{"kind": "field", "name": "note"}], "kind": "input"},
]
_RANGE_LATER = [
    {"title": "Contact", "elements": [{"kind": "field", "name": "name"}], "kind": "input"},
    {
        "title": "Dates",
        "elements": [
            {"kind": "field", "name": "start"},
            {"kind": "field", "name": "end"},
            {"kind": "field", "name": "note"},
        ],
        "kind": "input",
    },
]
_NO_RANGE_ERROR = {"start-date": "", "end-date": ""}
_PICKED = {"start-date": "2026-05-04", "end-date": "2026-05-01"}
# The entry screen's whole data with the pair on it, as its footer carries it to the endpoint.
_DATES_DATA = {
    "name__init": "",
    "name__err": "",
    "start__init": _NO_RANGE_ERROR,
    "start__err": _NO_RANGE_ERROR,
    "note__init": "",
    "note__err": "",
}
_DATES_ADVANCE = {
    "tai42_event": "page_advanced",
    "tai42_page": "Dates",
    "name": "alice",
    "start": _PICKED,
    **_DATES_DATA,
}


async def _seed_range(
    pages: list[dict[str, Any]], *, reactions: dict[str, Any] | None = None, invalid: dict[str, str] | None = None
) -> None:
    await _seed_form(_RANGE_QUESTION, _RANGE_SCHEMA, pages, reactions=reactions, invalid=invalid)


def _errors_of(out: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in out["data"].items() if key.endswith("__err")}


async def test_a_range_start_error_shows_on_the_start_end_of_the_one_error_object(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_range(_RANGE_FIRST, invalid={"start": "Pick a later first day"})
    stub_app.interactions.shape_errors = [_shape_error("start", FormShapeKind.MIN_DATE, minDate="2026-06-01")]
    request, aes_key, iv = _request(_shape_exchange(_DATES_ADVANCE, question=_RANGE_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert _errors_of(out) == {
        "name__err": "",
        "start__err": {"start-date": "Pick a later first day", "end-date": ""},
        "note__err": "",
    }
    assert out["data"]["start__init"] == _PICKED
    assert out["data"]["error_message"] == f"{_REFUSED} From: Pick a later first day"


async def test_a_range_end_error_shows_on_the_end_end_of_the_one_error_object(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_range(_RANGE_FIRST)
    stub_app.interactions.shape_errors = [_shape_error("end", FormShapeKind.RANGE_ORDER, rangeStart="start", by="date")]
    request, aes_key, iv = _request(_shape_exchange(_DATES_ADVANCE, question=_RANGE_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert _errors_of(out) == {
        "name__err": "",
        "start__err": {"start-date": "", "end-date": "End is before start"},
        "note__err": "",
    }
    assert out["data"]["error_message"] == f"{_REFUSED} To: The end date must be on or after the start date"


async def test_errors_on_both_range_ends_show_each_on_its_own_end(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_range(_RANGE_FIRST, invalid={"end": "Pick a later last day"})
    stub_app.interactions.shape_errors = [
        _shape_error("start", FormShapeKind.REQUIRED),
        _shape_error("end", FormShapeKind.MIN_DATE, minDate="2026-06-01"),
        _shape_error("name", FormShapeKind.REQUIRED),
    ]
    request, aes_key, iv = _request(_shape_exchange(_DATES_ADVANCE, question=_RANGE_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert _errors_of(out) == {
        "name__err": "This field is required",
        "start__err": {"start-date": "This field is required", "end-date": "Pick a later last day"},
        "note__err": "",
    }


async def test_a_clean_range_step_a_reaction_refuses_clears_the_range_error_object(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_range(_RANGE_FIRST, reactions={"page_advanced": ["Dates"]})
    stub_app.interactions.react_result = {"errors": {"start": "not available"}}
    data = {**_DATES_ADVANCE, "start__err": {"start-date": "Too early", "end-date": "Too early"}, "name__err": "Bad"}
    request, aes_key, iv = _request(_shape_exchange(data, question=_RANGE_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert _errors_of(out) == {"name__err": "", "start__err": _NO_RANGE_ERROR, "note__err": ""}
    assert out["data"]["error_message"] == f"{_REFUSED} From: not available"


async def test_a_range_on_a_later_screen_receives_its_error_object_forwarded(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_range(_RANGE_LATER)
    data = {"tai42_event": "page_advanced", "tai42_page": "Contact", "name": "alice", **_DATES_DATA}
    request, aes_key, iv = _request(_shape_exchange(data, question=_RANGE_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out == {
        "screen": "SCREEN_B",
        "data": {
            "start__init": _NO_RANGE_ERROR,
            "start__err": _NO_RANGE_ERROR,
            "note__init": "",
            "note__err": "",
            "name__val": "alice",
        },
    }


async def test_a_range_error_on_a_later_screen_fills_its_one_error_object(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_range(_RANGE_LATER)
    stub_app.interactions.shape_errors = [_shape_error("end", FormShapeKind.RANGE_SPAN, minDays=2)]
    data = {
        "tai42_event": "submitted",
        "name": "alice",
        "start": _PICKED,
        "start__init": _NO_RANGE_ERROR,
        "start__err": _NO_RANGE_ERROR,
        "note__init": "",
        "note__err": "",
        "name__val": "alice",
    }
    request, aes_key, iv = _request(_shape_exchange(data, screen="SCREEN_B", question=_RANGE_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert _errors_of(out) == {
        "start__err": {"start-date": "", "end-date": "Range length not allowed"},
        "note__err": "",
    }


# A form whose required text field and required date are each shown for several values of one
# controller, and a note shown on one value of the split text field (a chained split). Each split
# field is drawn as one control per case (``target__0``/``target__1``, ``day__0``/``day__1``,
# ``note__0``/``note__1``), which alone makes the form endpoint-driven; the second screen asks an email.
_MULTI_QUESTION = "int-multi-1"
_MULTI_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "title": "Kind", "enum": ["a", "b", "c"]},
        "target": {"type": "string", "title": "Target", "visibleWhen": {"field": "kind", "in": ["a", "b"]}},
        "day": {"type": "string", "title": "Day", "format": "date", "visibleWhen": {"field": "kind", "in": ["a", "c"]}},
        "note": {"type": "string", "title": "Note", "visibleWhen": {"field": "target", "equals": "x"}},
        "email": {"type": "string", "format": "email", "title": "Email"},
    },
    "required": ["kind", "target", "day"],
}
_MULTI_PAGES = [
    {
        "title": "First",
        "elements": [
            {"kind": "field", "name": "kind"},
            {"kind": "field", "name": "target"},
            {"kind": "field", "name": "day"},
            {"kind": "field", "name": "note"},
        ],
        "kind": "input",
    },
    {"title": "Second", "elements": [{"kind": "field", "name": "email"}], "kind": "input"},
]


async def _seed_multi(
    pages: list[dict[str, Any]] | None, schema: dict[str, Any] = _MULTI_SCHEMA
) -> list[dict[str, Any]]:
    """Cache the multi-value form and return its rendered screens."""
    form = EndpointForm(schema=schema, pages=pages, reactions=None, option_fields=[], invalid={}, required={})
    await cache_form(_MULTI_QUESTION, form)
    return build_form_flow(schema, pages)[0]["screens"]


def _multi_sent(pages: list[dict[str, Any]] | None) -> dict[str, Any]:
    """The data the multi-value form is sent with, which its first screen holds."""
    return build_flow_data(_MULTI_SCHEMA, {}, None, pages)


@pytest.mark.parametrize("undrawn", ["", "stale"])
async def test_a_step_hands_the_shown_multi_value_fields_answers_to_the_check(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, undrawn: str
):
    # Whatever an undrawn case carries, the shown case's value is the field's answer.
    screens = await _seed_multi(_MULTI_PAGES)
    entered = {"kind": "a", "target__0": "x", "day__0": "2026-01-05", "note__0": "n"}
    data = phone_footer_payload(screens[0], entered, _multi_sent(_MULTI_PAGES), undrawn=undrawn)
    request, aes_key, iv = _request(_shape_exchange(data, question=_MULTI_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert stub_app.interactions.shape_calls[-1]["values"] == {
        "kind": "a",
        "target": "x",
        "day": "2026-01-05",
        "note": "n",
    }
    assert out["screen"] == "SCREEN_B"
    assert {key: out["data"][key] for key in ("kind__val", "target__val", "day__val", "note__val")} == {
        "kind__val": "a",
        "target__val": "x",
        "day__val": "2026-01-05",
        "note__val": "n",
    }
    # No per-case entry rides on into the next screen's data.
    assert not [key for key in out["data"] if key.startswith(("target__0", "target__1", "day__0", "day__1"))]


async def test_a_step_reads_a_chained_split_fields_answer_from_its_controllers_shown_case(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    screens = await _seed_multi(_MULTI_PAGES)
    entered = {"kind": "b", "target__1": "x", "note__1": "m", "target__0": "y", "note__0": "old"}
    request, _, _ = _request(
        _shape_exchange(
            phone_footer_payload(screens[0], entered, _multi_sent(_MULTI_PAGES), undrawn="stale"),
            question=_MULTI_QUESTION,
        )
    )
    await flow_handler(request)
    assert stub_app.interactions.shape_calls[-1]["values"] == {"kind": "b", "target": "x", "note": "m"}


async def test_a_step_leaves_a_hidden_multi_value_field_unfilled(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    screens = await _seed_multi(_MULTI_PAGES)
    entered = {"kind": "c", "target__0": "stale", "day__1": "2026-01-05"}
    data = phone_footer_payload(screens[0], entered, _multi_sent(_MULTI_PAGES), undrawn="stale")
    request, aes_key, iv = _request(_shape_exchange(data, question=_MULTI_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert stub_app.interactions.shape_calls[-1]["values"] == {"kind": "c", "day": "2026-01-05"}
    assert out["screen"] == "SCREEN_B"
    assert out["data"]["target__val"] == ""


async def test_a_step_with_a_shown_multi_value_field_left_empty_hands_no_value_to_the_check(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # An empty shown field is unfilled: the check receives no value for it (a step's check is partial,
    # so the platform does not demand it until the submit).
    screens = await _seed_multi(_MULTI_PAGES)
    data = phone_footer_payload(screens[0], {"kind": "b", "target__1": ""}, _multi_sent(_MULTI_PAGES), undrawn="stale")
    request, _, _ = _request(_shape_exchange(data, question=_MULTI_QUESTION))
    await flow_handler(request)
    call = stub_app.interactions.shape_calls[-1]
    assert (call["partial"], call["values"]) == (True, {"kind": "b"})


async def test_a_request_from_a_screen_outside_the_form_reads_no_per_case_answer(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # No screen of the form names the cases the request could carry, so none is read as an answer.
    screens = await _seed_multi(_MULTI_PAGES)
    data = phone_footer_payload(screens[0], {"kind": "a", "target__0": "x"}, _multi_sent(_MULTI_PAGES), undrawn="stale")
    request, _, _ = _request(_shape_exchange(data, screen="ELSEWHERE", question=_MULTI_QUESTION))
    await flow_handler(request)
    assert stub_app.interactions.shape_calls[-1]["values"] == {"kind": "a"}


async def test_a_refused_step_puts_the_shown_cases_value_back_into_the_shared_init_carrier(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # Every case of a split field reads the one ``<field>__init`` carrier, so a refusal that keeps the
    # person on the screen hands it the shown case's value (never an empty one).
    screens = await _seed_multi(None)
    stub = stub_app.interactions
    stub.shape_errors = [_shape_error("email", FormShapeKind.FORMAT, format="email")]
    entered = {"kind": "a", "target__0": "x", "day__0": "2026-01-05", "email": "nope"}
    request, aes_key, iv = _request(
        _shape_exchange(phone_footer_payload(screens[0], entered, _multi_sent(None)), question=_MULTI_QUESTION)
    )
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert (out["data"]["target__init"], out["data"]["day__init"]) == ("x", "2026-01-05")
    assert not [key for key in out["data"] if key in ("target__0", "target__1", "day__0", "day__1")]


async def test_a_submit_hands_the_shown_multi_value_fields_answers_to_the_check_and_completes(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    screens = await _seed_multi(None)
    entered = {"kind": "a", "target__0": "x", "day__0": "2026-01-05", "email": "alice@example.org"}
    request, aes_key, iv = _request(
        _shape_exchange(
            phone_footer_payload(screens[0], entered, _multi_sent(None), undrawn="stale"), question=_MULTI_QUESTION
        )
    )
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert stub_app.interactions.shape_calls[-1]["values"] == {
        "kind": "a",
        "target": "x",
        "day": "2026-01-05",
        "email": "alice@example.org",
    }
    assert out["screen"] == "SUCCESS"
    assert out["data"]["extension_message_response"]["params"] == {
        "flow_token": ask_token(_MULTI_QUESTION),
        "Kind": "a",
        "Target": "x",
        "Day": "2026-01-05",
        "Email": "alice@example.org",
    }


async def test_a_submit_with_a_shown_multi_value_date_left_empty_is_refused_as_required(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    screens = await _seed_multi(None)
    stub = stub_app.interactions
    stub.shape_errors = [_shape_error("day", FormShapeKind.REQUIRED)]
    entered = {"kind": "c", "day__1": "", "email": "alice@example.org"}
    request, aes_key, iv = _request(
        _shape_exchange(
            phone_footer_payload(screens[0], entered, _multi_sent(None), undrawn="stale"), question=_MULTI_QUESTION
        )
    )
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert stub.shape_calls[-1]["values"] == {"kind": "c", "email": "alice@example.org"}
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["error_message"] == f"{_REFUSED} Day: This field is required"


# A split field on a later screen, gated on a controller collected on the first screen.
_LATER_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "title": "Kind", "enum": ["a", "b", "c"]},
        "later": {"type": "string", "title": "Later", "visibleWhen": {"field": "kind", "in": ["a", "b"]}},
    },
    "required": ["kind", "later"],
}
_LATER_PAGES = [
    {"title": "First", "elements": [{"kind": "field", "name": "kind"}], "kind": "input"},
    {"title": "Second", "elements": [{"kind": "field", "name": "later"}], "kind": "input"},
]


async def test_a_submit_reads_a_later_screens_split_field_from_the_earlier_controllers_value(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    screens = await _seed_multi(_LATER_PAGES, _LATER_SCHEMA)
    carried = {"kind__val": "b", "later__init": "", "later__err": "", "later__when_0": "a", "later__when_1": "b"}
    data = phone_footer_payload(screens[1], {"later__1": "y"}, carried, undrawn="stale")
    request, aes_key, iv = _request(_shape_exchange(data, screen="SCREEN_B", question=_MULTI_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert stub_app.interactions.shape_calls[-1]["values"] == {"kind": "b", "later": "y"}
    assert out["data"]["extension_message_response"]["params"] == {
        "flow_token": ask_token(_MULTI_QUESTION),
        "Kind": "b",
        "Later": "y",
    }


@pytest.mark.parametrize(
    ("entered", "shown"),
    [
        ({"kind": "a", "target__0": "x", "day__0": "2026-01-05", "note__0": "n"}, {"target", "day", "note"}),
        # Shown and left empty is shown.
        ({"kind": "b", "target__1": ""}, {"target"}),
        ({"kind": "c", "day__1": ""}, {"day"}),
        ({"kind": ""}, set()),
        # Filled, then hidden by another pick, or by none.
        ({"kind": "c", "target__0": "x", "note__0": "n"}, {"day"}),
        ({"kind": "", "target__0": "x", "day__0": "2026-01-05", "note__0": "n"}, set()),
    ],
)
@pytest.mark.parametrize("between", [False, True])
async def test_a_step_to_a_review_page_says_which_multi_value_fields_were_shown(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, entered: dict, shown: set, between: bool
):
    pages = [*_MULTI_PAGES, {"title": "Check", "elements": [], "kind": "review"}]
    if not between:
        pages = [{**pages[0], "elements": [*pages[0]["elements"], *pages[1]["elements"]]}, pages[2]]
    screens = await _seed_multi(pages)
    held = _multi_sent(pages)
    out: dict[str, Any] = {}
    for screen in screens[:-1]:
        data = phone_footer_payload(screen, entered if screen is screens[0] else {}, held, undrawn="stale")
        request, aes_key, iv = _request(_shape_exchange(data, screen=screen["id"], question=_MULTI_QUESTION))
        out = _decrypt_response(await flow_handler(request), aes_key, iv)
        held = out["data"]
    assert out["screen"] == screens[-1]["id"]
    assert set(out["data"]) == set(screens[-1]["data"])
    assert {key: value for key, value in out["data"].items() if key.endswith("__shown_")} == {
        f"{name}__shown_": name in shown for name in ("target", "day", "note")
    }
    assert not [name for name in ("target", "day", "note") if name not in shown and out["data"][f"{name}__val"]]


async def test_a_clean_advance_forwards_a_later_fields_compared_values(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    screens = await _seed_multi(_LATER_PAGES, _LATER_SCHEMA)
    sent = build_flow_data(_LATER_SCHEMA, {}, None, _LATER_PAGES)
    data = phone_footer_payload(screens[0], {"kind": "b"}, sent)
    request, aes_key, iv = _request(_shape_exchange(data, question=_MULTI_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert set(out["data"]) == set(screens[1]["data"])
    assert (out["data"]["later__when_0"], out["data"]["later__when_1"]) == ("a", "b")


async def test_a_field_change_on_a_split_field_hands_the_shown_cases_value_to_the_reaction(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    schema = {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "title": "Kind", "enum": ["a", "b", "c"]},
            "size": {
                "type": "string",
                "title": "Size",
                "enum": ["s", "m"],
                "visibleWhen": {"field": "kind", "in": ["a", "b"]},
            },
        },
    }
    reactions = {"field_changed": ["size"], "page_advanced": [], "submitted": False}
    form = EndpointForm(schema=schema, pages=None, reactions=reactions, option_fields=[], invalid={}, required={})
    await cache_form(_MULTI_QUESTION, form)
    screen = build_form_flow(schema, None, reactions=reactions)[0]["screens"][0]
    case_b = next(
        node["then"][0]
        for node in screen["layout"]["children"]
        if node.get("type") == "If" and node["then"][0]["name"] == "size__1"
    )
    payload = case_b["on-select-action"]["payload"]
    data = phone_payload(
        screen, payload, {"kind": "b", "size__1": "m"}, build_flow_data(schema, {}, None), undrawn="stale"
    )
    request, _, _ = _request(_shape_exchange(data, question=_MULTI_QUESTION))
    await flow_handler(request)
    assert stub_app.interactions.react_calls[-1]["partial_values"] == {"kind": "b", "size": "m"}


# --- a range with a time on each end: drawn, refused and summarised in drawing order -----------

_TIMED_QUESTION = "int-timed-1"
# The times are declared LAST in the schema; each draws right after its date.
_TIMED_SCHEMA = {
    "type": "object",
    "properties": {
        "start": {"type": "string", "format": "date", "title": "From"},
        "end": {"type": "string", "format": "date", "rangeStart": "start", "title": "To"},
        "note": {"type": "string", "title": "Note"},
        "start_time": {"type": "string", "format": "time", "title": "From time", "timeOf": "start"},
        "end_time": {"type": "string", "format": "time", "title": "To time", "timeOf": "end"},
    },
}
_TIMED_PAGES = [
    {
        "title": "Dates",
        "elements": [
            {"kind": "field", "name": "start"},
            {"kind": "field", "name": "end"},
            {"kind": "field", "name": "start_time"},
            {"kind": "field", "name": "end_time"},
        ],
        "kind": "input",
    },
    {"title": "Notes", "elements": [{"kind": "field", "name": "note"}], "kind": "input"},
]


def _timed_form(pages: list[dict[str, Any]] | None) -> EndpointForm:
    return EndpointForm(schema=_TIMED_SCHEMA, pages=pages, reactions=None, option_fields=[], invalid={}, required={})


async def _seed_timed(pages: list[dict[str, Any]] | None) -> None:
    await cache_form(_TIMED_QUESTION, _timed_form(pages))


def test_screen_fields_lists_each_time_right_after_its_date():
    fields_by_screen, current = screen_fields(_timed_form(_TIMED_PAGES), "SCREEN_A")
    assert current == 0
    assert fields_by_screen == [["start", "start_time", "end", "end_time"], ["note"]]
    page_less, _ = screen_fields(_timed_form(None), "SCREEN_A")
    assert page_less == [["start", "start_time", "end", "end_time", "note"]]


# A field declared BETWEEN the two range ends: the merged END and its time still follow the START's time.
_SPLIT_SCHEMA = {
    "type": "object",
    "properties": {
        "start": {"type": "string", "format": "date", "title": "From"},
        "note": {"type": "string", "title": "Note"},
        "end": {"type": "string", "format": "date", "rangeStart": "start", "title": "To"},
        "start_time": {"type": "string", "format": "time", "title": "From time", "timeOf": "start"},
        "end_time": {"type": "string", "format": "time", "title": "To time", "timeOf": "end"},
    },
}


def test_screen_fields_put_a_merged_end_and_its_time_after_the_start_time():
    form = EndpointForm(schema=_SPLIT_SCHEMA, pages=None, reactions=None, option_fields=[], invalid={}, required={})
    fields_by_screen, _ = screen_fields(form, "SCREEN_A")
    assert fields_by_screen == [["start", "start_time", "end", "end_time", "note"]]


async def test_a_clean_submit_lists_a_merged_end_time_label_after_the_start_time_label(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    form = EndpointForm(schema=_SPLIT_SCHEMA, pages=None, reactions=None, option_fields=[], invalid={}, required={})
    await cache_form(_TIMED_QUESTION, form)
    data = {
        "tai42_event": "submitted",
        "start": {"start-date": "2026-05-01", "end-date": "2026-05-02"},
        "note": "hello",
        "start_time": "09:00",
        "end_time": "10:00",
    }
    request, aes_key, iv = _request(_shape_exchange(data, question=_TIMED_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SUCCESS"
    params = out["data"]["extension_message_response"]["params"]
    assert list(params) == ["flow_token", "From", "From time", "To", "To time", "Note"]


async def test_a_same_day_earlier_end_time_at_a_step_is_refused_on_the_end_time_control(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_timed(_TIMED_PAGES)
    stub_app.interactions.shape_errors = [
        _shape_error(
            "end_time",
            FormShapeKind.RANGE_ORDER,
            rangeStart="start",
            by="time",
        )
    ]
    data = {
        "tai42_event": "page_advanced",
        "tai42_page": "Dates",
        "start": {"start-date": "2026-05-01", "end-date": "2026-05-01"},
        "start_time": "10:00",
        "end_time": "09:00",
        "start__init": _NO_RANGE_ERROR,
        "start__err": _NO_RANGE_ERROR,
        "start_time__init": "",
        "start_time__err": "",
        "end_time__init": "",
        "end_time__err": "",
        "note__init": "",
        "note__err": "",
    }
    request, aes_key, iv = _request(_shape_exchange(data, question=_TIMED_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert stub_app.interactions.shape_calls[0]["fields"] == ["start", "start_time", "end", "end_time"]
    assert out["data"]["end_time__err"] == "End time is before start"
    assert out["data"]["start_time__err"] == ""
    assert out["data"]["start__err"] == _NO_RANGE_ERROR
    assert out["data"]["error_message"] == f"{_REFUSED} To time: The end time must be on or after the start time"


async def test_a_clean_submit_of_a_timed_range_completes_with_the_labels_in_drawing_order(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_timed(None)
    data = {
        "tai42_event": "submitted",
        "start": {"start-date": "2026-05-01", "end-date": "2026-05-02"},
        "start_time": "09:00",
        "end_time": "10:00",
        "note": "hello",
    }
    request, aes_key, iv = _request(_shape_exchange(data, question=_TIMED_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SUCCESS"
    params = out["data"]["extension_message_response"]["params"]
    assert list(params) == ["flow_token", "From", "From time", "To", "To time", "Note"]
    assert params["From"] == "2026-05-01"
    assert params["To"] == "2026-05-02"


# --- the texts of the conversation: the pop-up summary, the could-not-update line, a control's words ---

_LINE_QUESTION = "int-lines-1"
_LINE_DEFAULT_NOTICE = "Sorry, this form could not be updated right now. Please try again."


def _word_replies(stub_app: _StubApp, **texts: str) -> None:
    """Have the route of the test pair's number set ``texts``, by code, in English."""
    stub_app.conversations.routes[PHONE_NUMBER_ID] = {code: {"en": text} for code, text in texts.items()}


async def _seed_lines(
    *,
    required: dict[str, str] | None = None,
    reactions: dict[str, Any] | None = None,
    schema: dict[str, Any] = _SHAPE_SCHEMA,
) -> None:
    form = EndpointForm(
        schema=schema,
        pages=_SHAPE_PAGES,
        reactions=reactions,
        option_fields=[],
        invalid={},
        required=required or {},
    )
    await cache_form(_LINE_QUESTION, form)


async def _seed_ask_less_lines() -> None:
    names = {"Name": "name", "Email address": "email", "Level": "level", "note": "note"}
    bounds = form_date_bounds(_SHAPE_SCHEMA, _SHAPE_PAGES)
    await cache_flow_form("hash1", _SHAPE_SCHEMA, names, _SHAPE_PAGES, [], bounds)


def _all_triggers() -> dict[str, Any]:
    return {
        "field_changed": list(_SHAPE_SCHEMA["properties"]),
        "page_advanced": [page["title"] for page in _SHAPE_PAGES],
        "submitted": True,
        "choices": [],
    }


async def _answered(flow_handler, data: dict[str, Any], *, token: str | None = None) -> dict[str, Any]:
    """The whole answer to a step of the form asked as ``_LINE_QUESTION``, or of the one ``token`` names."""
    request, aes_key, iv = _request(_shape_exchange(data, question=_LINE_QUESTION, token=token))
    return _decrypt_response(await flow_handler(request), aes_key, iv)


_ROUTE_REFUSAL_TEXTS = {
    "form_refused": {"en": "Please check: {fields}", "he": "יש לבדוק: {fields}"},
    "field_format_email": {"en": "Give an email address", "he": "נא להזין כתובת דואר"},
    "control_format_email": {"en": "Like name@example.com", "he": "כתובת דואר"},
}


@pytest.mark.parametrize("token", [None, notice_token("hash1")], ids=["ask", "ask-less"])
@pytest.mark.parametrize(
    ("language", "pop_up", "control"),
    [
        ("en", "Please check: Email address: Give an email address", "Like name@example.com"),
        ("he", "יש לבדוק: Email address: נא להזין כתובת דואר", "כתובת דואר"),
        # The route sets nothing for this language: the built-in texts.
        ("fr", f"{_REFUSED} Email address: Enter a valid email address", "Use name@example.com"),
    ],
)
async def test_a_shape_refusal_is_worded_by_the_route_in_the_persons_language(
    flow_env,
    flow_handler,
    stub_app: _StubApp,
    fake_redis: FakeRedis,
    token: str | None,
    language: str,
    pop_up: str,
    control: str,
):
    await _seed_lines()
    await _seed_ask_less_lines()
    stub_app.conversations.routes[PHONE_NUMBER_ID] = _ROUTE_REFUSAL_TEXTS
    stub_app.conversations.languages[WA_ID] = language
    stub_app.interactions.shape_errors = [_shape_error("email", FormShapeKind.FORMAT, format="email")]
    out = await _answered(flow_handler, _SHAPE_ADVANCE, token=token)
    assert out["data"]["error_message"] == pop_up
    assert out["data"]["email__err"] == control


@pytest.mark.parametrize("event", ["field_changed", "page_advanced"])
async def test_a_reactions_field_errors_are_listed_in_the_routes_refusal_text(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, event: str
):
    await _seed_lines(reactions=_all_triggers())
    _word_replies(stub_app, form_refused="Please check: {fields}")
    stub_app.interactions.react_result = {"errors": {"email": "already taken", "name": "too short"}}
    data = {**_SHAPE_ADVANCE, "email": "alice@example.org"}
    if event == "field_changed":
        data = {"tai42_event": event, "tai42_field": "email", "email": "a@b.co", **_CONTACT_DATA}
    out = await _answered(flow_handler, data)
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["error_message"] == "Please check: Email address: already taken; Name: too short"


async def test_a_reactions_field_errors_are_listed_in_the_built_in_refusal_text(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_lines(reactions=_all_triggers())
    stub_app.interactions.react_result = {"errors": {"email": "already taken", "name": "too short"}}
    out = await _answered(flow_handler, {**_SHAPE_ADVANCE, "email": "alice@example.org"})
    assert out["data"]["error_message"] == f"{_REFUSED} Email address: already taken; Name: too short"


async def test_a_clean_step_draws_no_text(flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis):
    await _seed_lines(reactions=_all_triggers())
    out = await _answered(flow_handler, {**_SHAPE_ADVANCE, "email": "alice@example.org"})
    assert out["screen"] == "SCREEN_B"
    assert stub_app.conversations.reply_texts_calls == []


_FAILED_TEMPLATE = "We could not refresh the form ({reason})."


@pytest.mark.parametrize(
    ("language", "shown"),
    [
        ("en", "We could not refresh the form (the values do not fit)."),
        ("he", "הטופס לא עודכן: the values do not fit"),
        ("fr", _LINE_DEFAULT_NOTICE),
    ],
)
async def test_a_reaction_door_error_fills_the_could_not_update_line_with_its_reason(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, language: str, shown: str
):
    await _seed_lines(reactions=_all_triggers())
    stub_app.conversations.routes[PHONE_NUMBER_ID] = {
        "form_update_failed": {"en": _FAILED_TEMPLATE, "he": "הטופס לא עודכן: {reason}"}
    }
    stub_app.conversations.languages[WA_ID] = language
    stub_app.interactions.react_error = FormReactionRequestError("the values do not fit")
    data = {"tai42_event": "field_changed", "tai42_field": "email", "email": "a@b.co", **_CONTACT_DATA}
    out = await _answered(flow_handler, data)
    assert out["data"]["error_message"] == shown


@pytest.mark.parametrize(
    ("case", "react_error"),
    [
        ("undeclared trigger", None),
        ("no event marker", None),
        ("unrenderable update", None),
        ("failed handler", FormReactionHandlerError("the lookup timed out")),
        ("any other failure", RuntimeError("handler blew up")),
    ],
)
async def test_every_other_failure_door_draws_the_could_not_update_line_with_no_reason(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, case: str, react_error: BaseException | None
):
    reactions = _all_triggers()
    if case == "undeclared trigger":
        reactions["field_changed"] = ["name"]
    schema: dict[str, Any] = _SHAPE_SCHEMA
    if case == "unrenderable update":
        listed = {"name": {"type": "string", "title": "Name", "enum": ["a", "b"]}}
        schema = {**_SHAPE_SCHEMA, "properties": {**_SHAPE_SCHEMA["properties"], **listed}}
    await _seed_lines(reactions=reactions, schema=schema)
    _word_replies(stub_app, form_update_failed=_FAILED_TEMPLATE)
    stub_app.interactions.react_error = react_error
    if case == "unrenderable update":
        # A replaced option whose second line is past Meta's 300-character cap cannot be rendered.
        stub_app.interactions.react_result = {
            "options": {"name": [{"value": "a", "label": "A", "description": "d" * 301}]}
        }
    data: dict[str, Any] = {"tai42_event": "field_changed", "tai42_field": "email", "email": "a@b.co", **_CONTACT_DATA}
    if case == "no event marker":
        data = {"email": "a@b.co", **_CONTACT_DATA}
    request, aes_key, iv = _request(_shape_exchange(data, question=_LINE_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["error_message"] == "We could not refresh the form ()."


@pytest.mark.parametrize(("texts", "shown"), [({"form_update_failed": "Not refreshed"}, "Not refreshed"), ({}, None)])
async def test_an_ask_less_failure_draws_the_could_not_update_line(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, texts: dict[str, str], shown: str | None
):
    await _seed_ask_less_lines()
    _word_replies(stub_app, **texts)
    out = await _answered(flow_handler, {"email": "a@b.co", **_CONTACT_DATA}, token=notice_token("hash1"))
    assert out["data"]["error_message"] == (shown or _LINE_DEFAULT_NOTICE)


async def test_a_missing_value_shows_the_callers_required_sentence(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_lines(required={"email": "We need your email"})
    stub_app.interactions.shape_errors = [_shape_error("email", FormShapeKind.REQUIRED)]
    request, aes_key, iv = _request(_shape_exchange(_SHAPE_ADVANCE, question=_LINE_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["email__err"] == "We need your email"
    assert out["data"]["error_message"] == f"{_REFUSED} Email address: We need your email"


async def test_a_missing_value_without_a_required_sentence_shows_the_controls_own_text(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # A caller ``invalid`` sentence words a broken shape, never a missing value.
    await _seed_lines()
    stub_app.interactions.shape_errors = [_shape_error("email", FormShapeKind.REQUIRED)]
    request, aes_key, iv = _request(_shape_exchange(_SHAPE_ADVANCE, question=_LINE_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["email__err"] == "This field is required"
    assert out["data"]["error_message"] == f"{_REFUSED} Email address: This field is required"


async def test_an_ask_less_missing_value_shows_the_carried_required_sentence(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    names = {"Name": "name", "Email address": "email", "Level": "level", "note": "note"}
    await cache_flow_form(
        "hash1", _SHAPE_SCHEMA, names, _SHAPE_PAGES, [], form_date_bounds(_SHAPE_SCHEMA, _SHAPE_PAGES)
    )
    stub_app.interactions.shape_errors = [_shape_error("email", FormShapeKind.REQUIRED)]
    data = {**_SHAPE_ADVANCE, "email__required": "We need your email", "email__invalid": "Not this one"}
    request, aes_key, iv = _request(_shape_exchange(data, token=notice_token("hash1")))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["email__err"] == "We need your email"


async def test_a_clean_advance_forwards_the_required_carriers(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_lines()
    carried = {
        "name__required": "We need your name",
        "email__required": "",
    }
    data = {**_SHAPE_ADVANCE, "email": "alice@example.org", **carried}
    request, aes_key, iv = _request(_shape_exchange(data, question=_LINE_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    for key, value in carried.items():
        assert out["data"][key] == value


# --- form pictures a reaction gives as a link ---

_PICTURE_LINK = "https://pics.example/a.jpg"


def _picture_slot_pages(*slots: str) -> list[dict[str, Any]]:
    display = [{"kind": "image", "slot": slot} for slot in slots] + [{"kind": "body", "slot": "caption"}]
    return [
        {
            "title": "Form",
            "elements": [*display, *({"kind": "field", "name": name} for name in ("tier", "level", "total"))],
            "kind": "input",
        }
    ]


async def _seed_pictures(*slots: str) -> None:
    await cache_form(_QUESTION_ID, _reacting_form(_SCHEMA, _picture_slot_pages(*slots)))


_TIER_CHANGED = {
    "action": "data_exchange",
    "flow_token": ask_token(_QUESTION_ID),
    "screen": "SCREEN_A",
    "data": {"tai42_event": "field_changed", "tai42_field": "tier", "tier": "g"},
}


async def test_a_reaction_picture_link_on_an_image_slot_is_embedded(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, picture_fetch: FakePictureFetch
):
    await _seed_pictures("preview")
    stub_app.interactions.react_result = {"display": {"preview": _PICTURE_LINK}}
    request, aes_key, iv = _request(_TIER_CHANGED)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["slot_preview"] == base64.b64encode(PICTURE_JPEG).decode()


async def test_a_link_on_a_text_slot_is_kept_as_text_and_nothing_is_fetched(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, picture_fetch: FakePictureFetch
):
    await _seed_pictures("preview")
    stub_app.interactions.react_result = {"display": {"caption": "https://text.example/page"}}
    request, aes_key, iv = _request(_TIER_CHANGED)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["slot_caption"] == "https://text.example/page"
    assert picture_fetch.calls == []


@pytest.mark.parametrize(
    ("texts", "shown"),
    [
        ({"form_update_failed": "We could not refresh the form ({reason})."}, "We could not refresh the form ()."),
        ({}, None),
    ],
)
async def test_a_reaction_picture_that_cannot_be_fetched_shows_the_update_failed_line(
    flow_env,
    flow_handler,
    stub_app: _StubApp,
    fake_redis: FakeRedis,
    picture_fetch: FakePictureFetch,
    texts: dict[str, str],
    shown: str | None,
):
    from tai42_kit.net import MediaFetchError

    await _seed_pictures("preview")
    _word_replies(stub_app, **texts)
    picture_fetch.faults[_PICTURE_LINK] = MediaFetchError(host="pics.example", status_code=404)
    stub_app.interactions.react_result = {"display": {"preview": _PICTURE_LINK}}
    request, aes_key, iv = _request(_TIER_CHANGED)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["error_message"] == (shown or _LINE_DEFAULT_NOTICE)
    assert "slot_preview" not in out["data"]


async def test_a_reaction_picture_link_that_cannot_be_parsed_is_refused_as_an_update_that_cannot_render(
    flow_env,
    flow_handler,
    stub_app: _StubApp,
    fake_redis: FakeRedis,
    picture_fetch: FakePictureFetch,
    caplog: pytest.LogCaptureFixture,
):
    await _seed_pictures("preview")
    stub_app.interactions.react_result = {"display": {"preview": "http://pics.example:abc/x.png"}}
    request, aes_key, iv = _request(_TIER_CHANGED)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["error_message"] == _LINE_DEFAULT_NOTICE
    assert "slot_preview" not in out["data"]
    assert picture_fetch.calls == []
    refused = [record for record in caplog.records if "cannot render" in record.getMessage()]
    assert [str(record.exc_info[1]) for record in refused if record.exc_info] == [
        "form picture link cannot be parsed (display slot 'preview')"
    ]


_STORED_PICTURE = "/api/interactions/media/" + "S" * 43


async def test_a_reaction_stored_picture_on_an_image_slot_is_embedded_and_on_a_text_slot_kept_as_text(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    from tai42_contract.interactions import StoredMedia

    await _seed_pictures("preview")
    stub_app.media.read_result = StoredMedia(mime="image/jpeg", data=PICTURE_JPEG)
    stub_app.interactions.react_result = {"display": {"preview": _STORED_PICTURE}}
    request, aes_key, iv = _request(_TIER_CHANGED)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["slot_preview"] == base64.b64encode(PICTURE_JPEG).decode()
    assert stub_app.media.read_calls == [("S" * 43, 300_000)]

    stub_app.media.read_calls.clear()
    stub_app.interactions.react_result = {"display": {"caption": _STORED_PICTURE}}
    request, aes_key, iv = _request(_TIER_CHANGED)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["slot_caption"] == _STORED_PICTURE
    assert stub_app.media.read_calls == []


@pytest.mark.parametrize(
    ("texts", "shown"),
    [
        ({"form_update_failed": "We could not refresh the form ({reason})."}, "We could not refresh the form ()."),
        ({}, None),
    ],
)
async def test_a_reaction_stored_picture_that_is_not_found_shows_the_update_failed_line(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, texts: dict[str, str], shown: str | None
):
    from tai42_contract.interactions import MediaNotFoundError

    await _seed_pictures("preview")
    _word_replies(stub_app, **texts)
    stub_app.media.read_error = MediaNotFoundError("stored media not found")
    stub_app.interactions.react_result = {"display": {"preview": _STORED_PICTURE}}
    request, aes_key, iv = _request(_TIER_CHANGED)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["error_message"] == (shown or _LINE_DEFAULT_NOTICE)
    assert "slot_preview" not in out["data"]


@pytest.mark.parametrize(
    ("texts", "shown"),
    [
        ({"form_update_failed": "We could not refresh the form ({reason})."}, "We could not refresh the form ()."),
        ({}, None),
    ],
)
async def test_a_reaction_picture_that_misses_the_time_limit_shows_the_update_failed_line(
    flow_env,
    flow_handler,
    stub_app: _StubApp,
    fake_redis: FakeRedis,
    picture_fetch: FakePictureFetch,
    picture_fetch_limit: float,
    caplog: pytest.LogCaptureFixture,
    texts: dict[str, str],
    shown: str | None,
):
    await _seed_pictures("preview")
    _word_replies(stub_app, **texts)
    picture_fetch.stalled.add(_PICTURE_LINK)
    stub_app.interactions.react_result = {"display": {"preview": _PICTURE_LINK}}
    request, aes_key, iv = _request(_TIER_CHANGED)
    async with asyncio.timeout(3.0):
        out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["error_message"] == (shown or _LINE_DEFAULT_NOTICE)
    assert "slot_preview" not in out["data"]
    limit_text = "form picture was not fetched within 0.2 seconds (display slot 'preview', host 'pics.example')"
    assert any(record.exc_info and str(record.exc_info[1]) == limit_text for record in caplog.records)


_SUBMIT = {
    "action": "data_exchange",
    "flow_token": ask_token(_QUESTION_ID),
    "screen": "SCREEN_A",
    "data": {"tai42_event": "submitted", "tier": "g"},
}


async def test_a_clean_submit_completes_as_without_its_display_and_fetches_no_picture(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, picture_fetch: FakePictureFetch
):
    from tai42_kit.net import MediaFetchError

    await _seed_pictures("preview")
    picture_fetch.faults[_PICTURE_LINK] = MediaFetchError(host="pics.example", status_code=404)
    answers = []
    for reaction in ({"values": {"total": "42"}}, {"values": {"total": "42"}, "display": {"preview": _PICTURE_LINK}}):
        stub_app.interactions.react_result = reaction
        request, aes_key, iv = _request(_SUBMIT)
        answers.append(_decrypt_response(await flow_handler(request), aes_key, iv))
    assert answers[0]["screen"] == "SUCCESS"
    assert answers[1] == answers[0]
    assert picture_fetch.calls == []


async def test_a_submit_a_reaction_refuses_embeds_its_display_picture(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, picture_fetch: FakePictureFetch
):
    await _seed_pictures("preview")
    stub_app.interactions.react_result = {"errors": {"tier": "not available"}, "display": {"preview": _PICTURE_LINK}}
    request, aes_key, iv = _request(_SUBMIT)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["slot_preview"] == base64.b64encode(PICTURE_JPEG).decode()
    assert "tier: not available" in out["data"]["error_message"]


async def test_a_submit_a_reaction_refuses_with_a_picture_that_cannot_be_fetched_shows_the_update_failed_line(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, picture_fetch: FakePictureFetch
):
    from tai42_kit.net import MediaFetchError

    await _seed_pictures("preview")
    picture_fetch.faults[_PICTURE_LINK] = MediaFetchError(host="pics.example", status_code=404)
    stub_app.interactions.react_result = {"errors": {"tier": "not available"}, "display": {"preview": _PICTURE_LINK}}
    request, aes_key, iv = _request(_SUBMIT)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["error_message"] == _LINE_DEFAULT_NOTICE
    assert "slot_preview" not in out["data"]


async def test_a_reaction_whose_pictures_take_the_data_over_the_budget_keeps_the_screen_and_shows_the_notice(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, picture_fetch: FakePictureFetch
):
    # Two pictures near the picture size are 773 336 bytes of base64, over the endpoint's budget.
    links = [f"https://pics.example/{n}.jpg" for n in range(2)]
    for link in links:
        picture_fetch.served[link] = PICTURE_JPEG + b"x" * (290_000 - len(PICTURE_JPEG))
    await _seed_pictures("p0", "p1")
    stub_app.interactions.react_result = {"display": {f"p{n}": link for n, link in enumerate(links)}}
    carried = {"slot_p0": "", "slot_p1": "", "slot_caption": "Hi"}
    request, aes_key, iv = _request(
        {**_TIER_CHANGED, "data": {"tai42_event": "page_advanced", "tai42_page": "Form", "tier": "g", **carried}}
    )
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out == {
        "screen": "SCREEN_A",
        "data": {**carried, "tier__init": "g", "error_message": _LINE_DEFAULT_NOTICE},
    }


async def test_a_reaction_on_a_form_without_picture_slots_that_takes_the_data_over_the_budget_shows_the_notice(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed(fake_redis, choices=["tier"])
    option_list = [{"value": f"v{n}", "label": f"Choice {n:06d}"} for n in range(25_000)]
    stub_app.interactions.react_result = {"options": {"tier": option_list}}
    request, aes_key, iv = _request(_TIER_CHANGED)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["error_message"] == _LINE_DEFAULT_NOTICE
    assert "tier__ds" not in out["data"]


async def test_a_reaction_on_a_form_without_picture_slots_within_the_budget_answers(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed(fake_redis, choices=["tier"])
    option_list = [{"value": f"v{n}", "label": f"Choice {n:06d}"} for n in range(15_000)]
    stub_app.interactions.react_result = {"options": {"tier": option_list}}
    request, aes_key, iv = _request(_TIER_CHANGED)
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["tier__ds"] == [{"id": f"v{n}", "title": f"Choice {n:06d}"} for n in range(15_000)]
    assert "error_message" not in out["data"]


# --- a date field's bounds ride the request -------------------------------------------------

_BOUND_SCHEMA = {
    "type": "object",
    "properties": {
        "label": {"type": "string", "title": "Label"},
        "when": {
            "type": "string",
            "format": "date",
            "title": "When",
            "minDate": "2026-01-01",
            "maxDate": "2026-12-31",
            "unavailableDates": ["2026-07-04", "sunday"],
        },
        "email": {"type": "string", "format": "email", "title": "Email"},
        "later": {"type": "string", "format": "date", "title": "Later", "unavailableDates": ["saturday"]},
    },
    "required": ["when"],
}
# The sidecar of an ask-less form: its schema without the bound values, which ride each send.
_BOUND_SIDECAR_SCHEMA = {
    **_BOUND_SCHEMA,
    "properties": {
        "label": {"type": "string", "title": "Label"},
        "when": {"type": "string", "format": "date", "title": "When"},
        "email": {"type": "string", "format": "email", "title": "Email"},
        "later": {"type": "string", "format": "date", "title": "Later"},
    },
}
_BOUND_PAGES = [
    {
        "title": "One",
        "elements": [{"kind": "field", "name": "label"}, {"kind": "field", "name": "when"}],
        "kind": "input",
    },
    {
        "title": "Two",
        "elements": [{"kind": "field", "name": "email"}, {"kind": "field", "name": "later"}],
        "kind": "input",
    },
]
_BOUND_CARRIED = {
    "when__min": "2026-03-01",
    "when__max": "2026-03-31",
    "when__unavailable": ["2026-03-10"],
    "when__days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
    "later__unavailable": [],
    "later__days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sun"],
}
_BOUND_ADVANCE = {
    "tai42_event": "page_advanced",
    "tai42_page": "One",
    "label": "x",
    "when": "2026-03-02",
    "label__init": "",
    "when__init": "",
    "email__init": "",
    "email__err": "",
    "later__init": "",
    **_BOUND_CARRIED,
}
_NOTIFY_TOKEN = notice_token("hash1")


async def _seed_bound_sidecar() -> None:
    from tai42_channel_whatsapp.flows_components import payload_labels

    names = {label: key for key, label in payload_labels(_BOUND_SIDECAR_SCHEMA["properties"]).items()}
    declared = form_date_bounds(_BOUND_SCHEMA, _BOUND_PAGES)
    await cache_flow_form("hash1", _BOUND_SIDECAR_SCHEMA, names, _BOUND_PAGES, [], declared)


def _checked_property(stub_app: _StubApp, name: str) -> dict[str, Any]:
    return stub_app.interactions.shape_calls[-1]["question"].format_payload["schema"]["properties"][name]


async def test_an_ask_less_step_checks_the_bounds_its_request_carries(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_bound_sidecar()
    request, aes_key, iv = _request(_shape_exchange(_BOUND_ADVANCE, token=_NOTIFY_TOKEN))
    _decrypt_response(await flow_handler(request), aes_key, iv)
    when = _checked_property(stub_app, "when")
    assert when["minDate"] == "2026-03-01"
    assert when["maxDate"] == "2026-03-31"
    assert when["unavailableDates"] == ["2026-03-10", "sunday"]
    assert _checked_property(stub_app, "later")["unavailableDates"] == ["saturday"]


async def test_an_ask_less_advance_forwards_every_date_fields_bound_carriers(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # An ask-less endpoint-driven form declares every date field's bound carriers on every screen.
    await _seed_bound_sidecar()
    request, aes_key, iv = _request(_shape_exchange(_BOUND_ADVANCE, token=_NOTIFY_TOKEN))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert {key: out["data"][key] for key in _BOUND_CARRIED} == _BOUND_CARRIED


async def test_an_asks_advance_forwards_only_the_later_fields_bound_carriers(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    form = EndpointForm(
        schema=_BOUND_SCHEMA, pages=_BOUND_PAGES, reactions=None, option_fields=[], invalid={}, required={}
    )
    await cache_form("int-bound-1", form)
    request, aes_key, iv = _request(_shape_exchange(_BOUND_ADVANCE, question="int-bound-1"))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    next_declared = set(build_form_flow(_BOUND_SCHEMA, _BOUND_PAGES)[0]["screens"][1]["data"])
    assert set(out["data"]) <= next_declared
    assert out["data"]["later__unavailable"] == []
    assert out["data"]["later__days"] == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sun"]
    assert not {"when__min", "when__max", "when__unavailable", "when__days"} & set(out["data"])
    # An ask's check reads its own per-send schema.
    assert _checked_property(stub_app, "when")["minDate"] == "2026-01-01"


async def test_a_malformed_bound_carrier_answers_the_vendor_error(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_bound_sidecar()
    request, aes_key, iv = _request(_shape_exchange({**_BOUND_ADVANCE, "when__min": "soon"}, token=_NOTIFY_TOKEN))
    response = await flow_handler(request)
    assert response.status_code == 200
    out = _decrypt_response(response, aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert "could not be updated" in out["data"]["error_message"]
    assert stub_app.interactions.shape_calls == []


async def test_a_request_lacking_a_bound_carrier_answers_the_vendor_error_naming_the_carrier(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, caplog
):
    # The published Flow declares ``when__max`` on every screen, so a request without it is not
    # what the Flow sends: the step is refused, never checked without that bound.
    await _seed_bound_sidecar()
    carried = {key: value for key, value in _BOUND_ADVANCE.items() if key != "when__max"}
    request, aes_key, iv = _request(_shape_exchange(carried, token=_NOTIFY_TOKEN))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert "could not be updated" in out["data"]["error_message"]
    assert stub_app.interactions.shape_calls == []
    refusals = [record.exc_info[1] for record in caplog.records if record.exc_info]
    assert any(isinstance(exc, ChannelInputError) and "'when__max'" in str(exc) for exc in refusals)


async def test_an_ask_less_merged_pair_checks_both_ends_against_the_starts_carried_bounds(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    # The one range control enforces the merged bounds for both ends, so the check does too: a
    # ``maxDate`` only the END declares rides the START's carrier and bounds the END.
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date", "title": "From"},
            "end": {"type": "string", "format": "date", "rangeStart": "start", "title": "To"},
            "email": {"type": "string", "format": "email", "title": "Email"},
        },
        "required": ["start", "end"],
    }
    pages = [
        {
            "title": "Dates",
            "elements": [
                {"kind": "field", "name": "start"},
                {"kind": "field", "name": "end"},
                {"kind": "field", "name": "email"},
            ],
            "kind": "input",
        }
    ]
    names = {"From": "start", "To": "end", "Email": "email"}
    await cache_flow_form("hash1", schema, names, pages, [], {"start": ["maxDate"]})
    stub_app.interactions.shape_errors = [_shape_error("end", FormShapeKind.MAX_DATE, maxDate="2026-06-30")]
    data = {
        "tai42_event": "submitted",
        "start": {"start-date": "2026-06-20", "end-date": "2026-07-10"},
        "email": "a@b.co",
        "start__init": _NO_RANGE_ERROR,
        "start__err": _NO_RANGE_ERROR,
        "email__init": "",
        "email__err": "",
        "start__max": "2026-06-30",
    }
    request, aes_key, iv = _request(_shape_exchange(data, token=_NOTIFY_TOKEN))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert _checked_property(stub_app, "start")["maxDate"] == "2026-06-30"
    assert _checked_property(stub_app, "end")["maxDate"] == "2026-06-30"
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["start__err"] == {
        "start-date": "",
        "end-date": "Choose an earlier date",
    }


# --- a date-time field's bounds ride the request -----------------------------------------------

_AT_SCHEMA = {
    "type": "object",
    "properties": {
        "label": {"type": "string", "title": "Label"},
        "at": {
            "type": "string",
            "format": "date-time",
            "title": "At",
            "minDate": "2026-01-01",
            "maxDate": "2026-12-31",
        },
        "email": {"type": "string", "format": "email", "title": "Email"},
        "later": {"type": "string", "format": "date-time", "title": "Later", "unavailableDates": ["saturday"]},
    },
    "required": ["at"],
}
# A sidecar still holding an earlier send's bound: the check reads the bound the request carries.
_AT_STALE_SIDECAR_SCHEMA = {
    **_AT_SCHEMA,
    "properties": {
        **_AT_SCHEMA["properties"],
        "at": {"type": "string", "format": "date-time", "title": "At", "minDate": "2026-01-01"},
        "later": {"type": "string", "format": "date-time", "title": "Later"},
    },
}
_AT_PAGES = [
    {
        "title": "One",
        "elements": [{"kind": "field", "name": "label"}, {"kind": "field", "name": "at"}],
        "kind": "input",
    },
    {
        "title": "Two",
        "elements": [{"kind": "field", "name": "email"}, {"kind": "field", "name": "later"}],
        "kind": "input",
    },
]
_AT_CARRIED = {
    "at__min": "2026-03-01",
    "at__max": "2026-03-31",
    "later__unavailable": [],
    "later__days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sun"],
}
_AT_ADVANCE = {
    "tai42_event": "page_advanced",
    "tai42_page": "One",
    "label": "x",
    "at": "2026-02-15T10:00:00Z",
    "label__init": "",
    "label__err": "",
    "at__init": "",
    "at__err": "",
    "email__init": "",
    "email__err": "",
    "later__init": "",
    "later__err": "",
    **_AT_CARRIED,
}


async def _seed_at_sidecar() -> None:
    names = {"Label": "label", "At": "at", "Email": "email", "Later": "later"}
    await cache_flow_form(
        "hash1", _AT_STALE_SIDECAR_SCHEMA, names, _AT_PAGES, [], form_date_bounds(_AT_SCHEMA, _AT_PAGES)
    )


async def test_an_ask_less_step_refuses_a_date_time_answer_outside_the_bound_its_request_carries(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_at_sidecar()
    stub_app.interactions.shape_errors = [_shape_error("at", FormShapeKind.MIN_DATE, minDate="2026-03-01")]
    request, aes_key, iv = _request(_shape_exchange(_AT_ADVANCE, token=_NOTIFY_TOKEN))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    at = _checked_property(stub_app, "at")
    assert at["minDate"] == "2026-03-01"
    assert at["maxDate"] == "2026-03-31"
    assert _checked_property(stub_app, "later")["unavailableDates"] == ["saturday"]
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["at__err"] == "Choose a later date"
    assert {key: out["data"][key] for key in _AT_CARRIED} == _AT_CARRIED


async def test_an_ask_less_advance_forwards_every_date_time_fields_bound_carriers(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_at_sidecar()
    request, aes_key, iv = _request(_shape_exchange(_AT_ADVANCE, token=_NOTIFY_TOKEN))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert {key: out["data"][key] for key in _AT_CARRIED} == _AT_CARRIED


async def test_an_asks_date_time_check_reads_its_own_per_send_schema(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    form = EndpointForm(schema=_AT_SCHEMA, pages=_AT_PAGES, reactions=None, option_fields=[], invalid={}, required={})
    await cache_form("int-at-1", form)
    request, aes_key, iv = _request(_shape_exchange(_AT_ADVANCE, question="int-at-1"))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert _checked_property(stub_app, "at")["minDate"] == "2026-01-01"
    assert out["screen"] == "SCREEN_B"
    assert set(out["data"]) <= set(build_form_flow(_AT_SCHEMA, _AT_PAGES)[0]["screens"][1]["data"])
    # No control binds a date-time field's carriers and the ask's check reads its own schema, so none rides.
    assert not set(_AT_CARRIED) & set(out["data"])


# --- a two-picker range: the END picker's lower bound follows the START after each exchange ----------

_FLOOR_QUESTION = "int-floor-1"
_FLOOR_SCHEMA = {
    "type": "object",
    "properties": {
        "mode": {"type": "string", "enum": ["one", "two"], "title": "Mode"},
        "start": {"type": "string", "format": "date", "title": "From"},
        "end": {"type": "string", "format": "date", "rangeStart": "start", "minDate": "2026-04-01", "title": "To"},
    },
    "required": ["start", "end"],
}
# A review page keeps the pair two pickers on one screen.
_FLOOR_PAGES = [
    {
        "title": "Dates",
        "elements": [
            {"kind": "field", "name": "mode"},
            {"kind": "field", "name": "start"},
            {"kind": "field", "name": "end"},
        ],
        "kind": "input",
    },
    {"title": "Check", "elements": [], "kind": "review"},
]
# The pair split over two screens: the START collected first, the END drawn next.
_FLOOR_SPLIT_PAGES = [
    {
        "title": "From",
        "elements": [{"kind": "field", "name": "mode"}, {"kind": "field", "name": "start"}],
        "kind": "input",
    },
    {"title": "To", "elements": [{"kind": "field", "name": "end"}], "kind": "input"},
]


def _floor_schema(**start: Any) -> dict[str, Any]:
    properties = dict(_FLOOR_SCHEMA["properties"])
    properties["start"] = {**properties["start"], **start}
    return {**_FLOOR_SCHEMA, "properties": properties}


async def _seed_floor(
    schema: dict[str, Any] | None = None,
    pages: list[dict[str, Any]] | None = None,
    reactions: dict[str, Any] | None = None,
) -> None:
    form = EndpointForm(
        schema=schema or _FLOOR_SCHEMA,
        pages=pages or _FLOOR_PAGES,
        reactions=reactions,
        option_fields=[],
        invalid={},
        required={},
    )
    await cache_form(_FLOOR_QUESTION, form)


def _floor_screen_data(schema: dict[str, Any] | None = None, pages: list[dict[str, Any]] | None = None) -> dict:
    # The entry screen's whole data as the send started it, which every action of the screen echoes.
    return build_flow_data(schema or _FLOOR_SCHEMA, {}, {}, pages or _FLOOR_PAGES)


def _start_picked(start: str, mode: str = "one", **extra: Any) -> dict[str, Any]:
    return {
        "tai42_event": "field_changed",
        "tai42_field": "start",
        "mode": mode,
        "start": start,
        "end": "",
        **_floor_screen_data(),
        **extra,
    }


async def test_a_start_pick_without_a_reaction_floors_the_end_picker_on_the_same_screen(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_floor()
    request, aes_key, iv = _request(_shape_exchange(_start_picked("2026-05-04"), question=_FLOOR_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert "error_message" not in out["data"]
    assert out["data"]["end__floor"] == "2026-05-04"
    assert out["data"]["start__init"] == "2026-05-04"
    # The form declares no reaction: the exchange runs none.
    assert stub_app.interactions.react_calls == []
    assert set(out["data"]) <= set(build_form_flow(_FLOOR_SCHEMA, _FLOOR_PAGES)[0]["screens"][0]["data"])


async def test_a_start_before_the_ends_own_min_date_leaves_the_own_min_date_as_the_floor(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_floor()
    request, aes_key, iv = _request(_shape_exchange(_start_picked("2026-03-02"), question=_FLOOR_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["end__floor"] == "2026-04-01"


async def test_a_hidden_start_gives_the_end_picker_no_floor(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    schema = _floor_schema(visibleWhen={"field": "mode", "equals": "two"})
    await _seed_floor(schema)
    data = {**_start_picked("2026-05-04", mode="one"), **_floor_screen_data(schema)}
    request, aes_key, iv = _request(_shape_exchange(data, question=_FLOOR_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["end__floor"] == "2026-04-01"


async def test_an_exchange_from_a_field_that_neither_reacts_nor_floors_is_the_vendor_error(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_floor()
    data = {**_start_picked("2026-05-04"), "tai42_field": "end"}
    request, aes_key, iv = _request(_shape_exchange(data, question=_FLOOR_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["error_message"]
    # The vendor-error answer floors the END picker from the START the screen shows.
    assert out["data"]["end__floor"] == "2026-05-04"


async def test_a_start_a_reaction_sets_floors_the_end_picker(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_floor(reactions={"field_changed": ["mode"], "page_advanced": [], "submitted": False, "choices": []})
    stub_app.interactions.react_result = {"values": {"start": "2026-05-06"}}
    data = {**_start_picked(""), "tai42_field": "mode", "mode": "two"}
    request, aes_key, iv = _request(_shape_exchange(data, question=_FLOOR_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["start__init"] == "2026-05-06"
    assert out["data"]["end__floor"] == "2026-05-06"


async def test_a_caller_reaction_on_the_start_runs_and_the_floor_still_follows(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_floor(reactions={"field_changed": ["start"], "page_advanced": [], "submitted": False, "choices": []})
    request, aes_key, iv = _request(_shape_exchange(_start_picked("2026-05-04"), question=_FLOOR_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert stub_app.interactions.react_calls[-1]["event"] == FieldChangedEvent(field="start")
    assert out["data"]["end__floor"] == "2026-05-04"


@pytest.mark.parametrize(
    "react_error", [FormReactionHandlerError("the lookup timed out"), RuntimeError("handler blew up")]
)
async def test_a_failed_caller_reaction_on_the_start_still_floors_the_end_picker_from_the_start_shown(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, react_error: BaseException
):
    await _seed_floor(reactions={"field_changed": ["start"], "page_advanced": [], "submitted": False, "choices": []})
    stub_app.interactions.react_error = react_error
    # The previous exchange floored the END at an earlier pick; the person now picks an earlier START.
    data = _start_picked("2026-05-02", end__floor="2026-05-10")
    request, aes_key, iv = _request(_shape_exchange(data, question=_FLOOR_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["error_message"]
    assert out["data"]["start__init"] == "2026-05-02"
    assert out["data"]["end__floor"] == "2026-05-02"


async def test_a_refused_step_keeps_the_order_sentence_and_refreshes_the_floor(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_floor()
    order = _shape_error("end", FormShapeKind.RANGE_ORDER, rangeStart="start", by="date")
    stub_app.interactions.shape_errors = [order]
    data = {
        **_floor_screen_data(),
        "tai42_event": "page_advanced",
        "tai42_page": "Dates",
        "mode": "one",
        "start": "2026-05-04",
        "end": "2026-04-20",
    }
    request, aes_key, iv = _request(_shape_exchange(data, question=_FLOOR_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_A"
    assert out["data"]["end__floor"] == "2026-05-04"
    assert out["data"]["end__init"] == "2026-04-20"
    assert out["data"]["end__err"] == "End is before start"
    # The check reads the declared bound, never the drawn floor.
    assert _checked_property(stub_app, "end")["minDate"] == "2026-04-01"


async def test_an_advance_floors_the_next_screens_end_picker_from_the_collected_start(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _seed_floor(pages=_FLOOR_SPLIT_PAGES)
    data = {
        **_floor_screen_data(pages=_FLOOR_SPLIT_PAGES),
        "tai42_event": "page_advanced",
        "tai42_page": "From",
        "mode": "one",
        "start": "2026-05-04",
    }
    request, aes_key, iv = _request(_shape_exchange(data, question=_FLOOR_QUESTION))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert out["data"]["end__floor"] == "2026-05-04"
    # An ask's END binds its floor; its declared minDate rides nothing.
    assert "end__min" not in out["data"]
    assert set(out["data"]) <= set(build_form_flow(_FLOOR_SCHEMA, _FLOOR_SPLIT_PAGES)[0]["screens"][1]["data"])


async def test_an_ask_less_start_pick_floors_the_end_picker_and_keeps_the_read_back_bound(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    names = {label: key for key, label in payload_labels(_FLOOR_SCHEMA["properties"]).items()}
    declared = form_date_bounds(_FLOOR_SCHEMA, _FLOOR_PAGES)
    stripped = schema_without_date_bound_values(_FLOOR_SCHEMA)
    await cache_flow_form("hash1", stripped, names, _FLOOR_PAGES, [], declared)
    screen_data = build_flow_data(_FLOOR_SCHEMA, {}, {}, _FLOOR_PAGES, askless=True)
    assert screen_data["end__min"] == "2026-04-01"
    data = {**_start_picked("2026-05-04"), **screen_data}
    request, aes_key, iv = _request(_shape_exchange(data, token=_NOTIFY_TOKEN))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert "error_message" not in out["data"]
    assert out["data"]["end__floor"] == "2026-05-04"
    assert out["data"]["end__min"] == "2026-04-01"


async def test_an_ask_less_request_lacking_a_bound_carrier_keeps_the_echoed_floor(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    names = {label: key for key, label in payload_labels(_FLOOR_SCHEMA["properties"]).items()}
    declared = form_date_bounds(_FLOOR_SCHEMA, _FLOOR_PAGES)
    stripped = schema_without_date_bound_values(_FLOOR_SCHEMA)
    await cache_flow_form("hash1", stripped, names, _FLOOR_PAGES, [], declared)
    screen_data = build_flow_data(_FLOOR_SCHEMA, {}, {}, _FLOOR_PAGES, askless=True)
    data = {**_start_picked("2026-05-04"), **screen_data, "end__floor": "2026-05-10"}
    del data["end__min"]
    request, aes_key, iv = _request(_shape_exchange(data, token=_NOTIFY_TOKEN))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["data"]["error_message"]
    # Without the form's bounds no floor can be drawn: the answer keeps the floor the request echoed.
    assert out["data"]["end__floor"] == "2026-05-10"


# --- a date and time drawn as two controls is one field of the platform's ------------------------

_SPLIT_AT_SCHEMA = split_schema(
    {
        "type": "object",
        "properties": {"at": {"type": "string", "format": "date-time", "title": "When"}, "note": {"type": "string"}},
    },
    (),
    "Asia/Jerusalem",
)


async def _at_exchange(flow_handler: Any, data: dict[str, Any]) -> dict[str, Any]:
    await cache_form(_QUESTION_ID, _reacting_form(_SPLIT_AT_SCHEMA, None))
    payload = {"action": "data_exchange", "flow_token": ask_token(_QUESTION_ID), "screen": "SCREEN_A", "data": data}
    request, aes_key, iv = _request(payload)
    return _decrypt_response(await flow_handler(request), aes_key, iv)


async def test_a_reaction_reads_and_writes_a_date_and_time_as_one_field(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    stub_app.interactions.react_result = {"values": {"at": "2026-07-02T08:00:00Z"}, "errors": {"at": "Taken"}}
    out = await _at_exchange(
        flow_handler,
        {
            "tai42_event": "field_changed",
            "tai42_field": "at__time",
            "at__date": "2026-07-01",
            "at__time": "9:30",
        },
    )
    (call,) = stub_app.interactions.react_calls
    assert call["event"] == FieldChangedEvent(field="at")
    assert call["partial_values"] == {"at": "2026-07-01T09:30:00+03:00"}
    assert (out["data"]["at__date__init"], out["data"]["at__time__init"]) == ("2026-07-02", "11:00")
    assert out["data"]["error_message"] == f"{_REFUSED} When: Taken"


@pytest.mark.parametrize(
    ("filled", "missing", "sentence"),
    [({"at__date": "2026-07-01"}, "at__time", "Use HH:MM"), ({"at__time": "09:30"}, "at__date", "Use YYYY-MM-DD")],
)
async def test_a_date_and_time_with_one_part_filled_is_refused_at_the_other(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis, filled, missing, sentence
):
    out = await _at_exchange(flow_handler, {"tai42_event": "submitted", "at__date": "", "at__time": "", **filled})
    assert out["data"][f"{missing}__err"] == sentence
    assert stub_app.interactions.react_calls == []


async def test_a_date_and_time_with_no_part_filled_is_left_to_the_forms_own_check(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await _at_exchange(flow_handler, {"tai42_event": "submitted", "at__date": "", "at__time": "", "note": "x"})
    (call,) = stub_app.interactions.react_calls
    assert call["partial_values"] == {"note": "x"}


# --- a review page's choices: the list and the picks reach it through the data endpoint --------------

_REVIEWED_SCHEMA = {
    "type": "object",
    "properties": {
        "tier": {"type": "string", "oneOf": [{"const": "s", "title": "Small"}, {"const": "l", "title": "Large"}]},
        "extras": {"type": "array", "items": {"type": "string"}, "control": "dropdown"},
    },
}
_REVIEWED_PAGES = [
    {
        "title": "Ask",
        "elements": [{"kind": "field", "name": "tier"}, {"kind": "field", "name": "extras"}],
        "kind": "input",
    },
    {"title": "Check", "elements": [], "kind": "review"},
]
_SENT_EXTRAS = {"extras": [{"value": "x", "label": "Extra"}, {"value": "y", "label": "Yours"}]}


@pytest.mark.parametrize("replaced", [False, True])
async def test_an_advance_hands_the_review_page_the_lists_and_the_picks(
    replaced: bool, flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    await cache_form(
        "int-review-1",
        EndpointForm(
            schema=_REVIEWED_SCHEMA,
            pages=_REVIEWED_PAGES,
            reactions={"page_advanced": ["Ask"]},
            option_fields=["extras"],
            invalid={},
            required={},
        ),
    )
    if replaced:
        stub_app.interactions.react_result = {"options": {"extras": [{"value": "x", "label": "Renamed"}]}}
    sent = build_flow_data(_REVIEWED_SCHEMA, {}, _SENT_EXTRAS, _REVIEWED_PAGES)
    advance = {**sent, "tai42_event": "page_advanced", "tai42_page": "Ask", "tier": "l", "extras": ["x"]}
    request, aes_key, iv = _request(_shape_exchange(advance, question="int-review-1"))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert out["screen"] == "SCREEN_B"
    assert out["data"]["tier__val"] == "l"
    assert out["data"]["extras__val"] == ["x"]
    assert out["data"]["tier__ds"] == sent["tier__ds"]
    assert out["data"]["extras__ds"] == ([{"id": "x", "title": "Renamed"}] if replaced else sent["extras__ds"])
    flow_json, _ = build_form_flow(_REVIEWED_SCHEMA, _REVIEWED_PAGES, {"extras"}, {"page_advanced": ["Ask"]})
    assert out["data"]["tier__picked_"] == "Large"
    assert out["data"]["extras__picked_"] == ("Renamed" if replaced else "Extra")
    assert set(out["data"]) <= set(flow_json["screens"][1]["data"])


@pytest.mark.parametrize(
    ("extras", "tier", "picked"),
    [(["x", "y"], "s", ("Extra, Yours", "Small")), ([], "", ("", ""))],
)
async def test_a_review_page_gets_the_names_of_all_the_picks_or_of_none(
    extras: list[str], tier: str, picked: tuple[str, str], flow_env, flow_handler, stub_app, fake_redis: FakeRedis
):
    form = EndpointForm(_REVIEWED_SCHEMA, _REVIEWED_PAGES, {"page_advanced": ["Ask"]}, ["extras"], {}, {})
    await cache_form("int-review-2", form)
    sent = build_flow_data(_REVIEWED_SCHEMA, {}, _SENT_EXTRAS, _REVIEWED_PAGES)
    advance = {**sent, "tai42_event": "page_advanced", "tai42_page": "Ask", "tier": tier, "extras": extras}
    request, aes_key, iv = _request(_shape_exchange(advance, question="int-review-2"))
    out = _decrypt_response(await flow_handler(request), aes_key, iv)
    assert (out["data"]["extras__picked_"], out["data"]["tier__picked_"]) == picked


# --- an update sets a field of another page than the one it answers --------------------------------

_PAGED_QUESTION = "int-paged-1"
_PAGED_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "title": "Name"},
        "agree": {"type": "boolean", "title": "Agree"},
        "tier": {"type": "string", "title": "Tier", "enum": ["g", "s"]},
        "note": {"type": "string", "title": "Note"},
        "start": {"type": "string", "title": "From", "format": "date"},
        "end": {"type": "string", "title": "To", "format": "date", "rangeStart": "start"},
        "last": {"type": "string", "title": "Last"},
    },
}


def _input_pages(*groups: tuple[str, ...]) -> list[dict[str, Any]]:
    return [
        {"title": str(n), "elements": [{"kind": "field", "name": name} for name in names], "kind": "input"}
        for n, names in enumerate(groups)
    ]


class _Phone:
    """A person filling an endpoint-driven form: each request is what the screen they are on sends."""

    def __init__(self, handler, schema: dict[str, Any], pages: list[dict[str, Any]], values=None) -> None:
        self._handler = handler
        self._form = _reacting_form(schema, pages)
        # Only a selectable control has an event of its own.
        reactions = {
            **(self._form.reactions or {}),
            "field_changed": ["tier"] if "tier" in schema["properties"] else [],
        }
        self._form = dataclasses.replace(self._form, reactions=reactions)
        self.screens = build_form_flow(schema, pages, reactions=reactions)[0]["screens"]
        self.held = build_flow_data(schema, values, None, pages, reactions=reactions)
        self._at = 0

    async def _send(self, data: dict[str, Any]) -> dict[str, Any]:
        await cache_form(_PAGED_QUESTION, self._form)
        screen = self.screens[self._at]["id"]
        request, aes_key, iv = _request(_shape_exchange(data, screen=screen, question=_PAGED_QUESTION))
        out = _decrypt_response(await self._handler(request), aes_key, iv)
        if out["screen"] != "SUCCESS":
            self._at = [screen["id"] for screen in self.screens].index(out["screen"])
            self.held = out["data"]
        return out

    async def press(self, **entered: Any) -> dict[str, Any]:
        """Press the page's button with the page's controls holding ``entered``."""
        screen = self.screens[self._at]
        children = screen["layout"]["children"]
        if not any(key.endswith("__init") for key in screen["data"]):
            # A page with no control of its own sends its data alone.
            children = children[-1:]
        page = {"layout": {"children": children}}
        return await self._send(phone_footer_payload(page, entered, self.held))

    async def pick(self, name: str, **entered: Any) -> dict[str, Any]:
        """Pick in the control ``name`` with the page's controls holding ``entered``."""
        screen = self.screens[self._at]
        control = next(node for node in screen["layout"]["children"] if node.get("name") == name)
        return await self._send(phone_payload(screen, control["on-select-action"]["payload"], entered, self.held))


def _params(out: dict[str, Any]) -> dict[str, Any]:
    return out["data"]["extension_message_response"]["params"]


async def test_an_update_of_an_earlier_pages_field_is_read_by_the_next_page_and_the_submit(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    pages = _input_pages(("name", "agree"), ("tier", "note"), ("last",))
    phone = _Phone(flow_handler, _PAGED_SCHEMA | {"properties": _without_range()}, pages)
    stub_app.interactions.react_result = {}
    await phone.press(name="alice", agree=True)
    stub_app.interactions.react_result = {"values": {"name": "bob", "agree": False}}
    stayed = await phone.pick("tier", tier="g", note="typed")
    assert (stayed["screen"], stayed["data"]["name__val"], stayed["data"]["agree__val"]) == ("SCREEN_B", "bob", False)
    assert stayed["data"]["note__init"] == "typed"
    stub_app.interactions.react_result = {}
    advanced = await phone.press(tier="g", note="typed")
    assert (advanced["screen"], advanced["data"]["name__val"]) == ("SCREEN_C", "bob")
    submitted = _params(await phone.press(last="end"))
    assert (submitted["Name"], submitted["Agree"], submitted["Note"]) == ("bob", False, "typed")


def _without_range() -> dict[str, Any]:
    return {name: prop for name, prop in _PAGED_SCHEMA["properties"].items() if name not in ("start", "end")}


async def test_a_refused_submit_keeps_what_its_update_set_on_an_earlier_page(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    schema = {"type": "object", "properties": _without_range()}
    phone = _Phone(flow_handler, schema, _input_pages(("name", "agree"), ("tier", "note", "last")))
    stub_app.interactions.react_result = {}
    await phone.press(name="alice", agree=True)
    stub_app.interactions.react_result = {"values": {"name": "bob"}, "errors": {"note": "too short"}}
    refused = await phone.press(tier="g", note="x")
    assert (refused["screen"], refused["data"]["name__val"]) == ("SCREEN_B", "bob")
    stub_app.interactions.react_result = {}
    assert _params(await phone.press(tier="g", note="longer"))["Name"] == "bob"


async def test_an_update_of_a_field_on_its_own_page_sets_its_control_alone(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    schema = {"type": "object", "properties": _without_range()}
    phone = _Phone(flow_handler, schema, _input_pages(("tier", "note"), ("name", "agree", "last")))
    stub_app.interactions.react_result = {"values": {"note": "set"}}
    out = await phone.pick("tier", tier="g")
    assert out["data"]["note__init"] == "set"
    assert "note__val" not in out["data"]


@pytest.mark.parametrize(
    ("values", "pair"),
    [
        ({"start": "2026-05-02"}, {"start-date": "2026-05-02", "end-date": "2026-05-09"}),
        ({"end": "2026-05-08"}, {"start-date": "2026-05-01", "end-date": "2026-05-08"}),
        ({"end": None}, {"start-date": "2026-05-01", "end-date": ""}),
    ],
)
async def test_an_update_of_one_end_of_a_range_on_a_later_page_keeps_the_other(
    values: dict, pair: dict, flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    filled = {"start": "2026-05-01", "end": "2026-05-09"}
    pages = _input_pages(("tier", "name", "agree"), ("note",), ("start", "end", "last"))
    phone = _Phone(flow_handler, _PAGED_SCHEMA, pages, filled)
    stub_app.interactions.react_result = {"values": values}
    stayed = await phone.pick("tier", tier="g")
    assert (stayed["screen"], stayed["data"]["start__init"]) == ("SCREEN_A", pair)
    phone = _Phone(flow_handler, _PAGED_SCHEMA, pages, filled)
    advanced = await phone.press(tier="g")
    assert (advanced["screen"], advanced["data"]["start__init"]) == ("SCREEN_B", pair)
    stub_app.interactions.react_result = {}
    assert (await phone.press())["data"]["start__init"] == pair


async def test_an_update_of_one_end_of_a_range_on_an_earlier_page_reaches_the_submit(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    phone = _Phone(
        flow_handler, _PAGED_SCHEMA, _input_pages(("start", "end"), ("tier", "name", "agree", "note", "last"))
    )
    stub_app.interactions.react_result = {}
    await phone.press(start={"start-date": "2026-05-01", "end-date": "2026-05-09"})
    stub_app.interactions.react_result = {"values": {"start": "2026-05-02"}}
    stayed = await phone.pick("tier", tier="g")
    assert stayed["data"]["start__val"] == {"start-date": "2026-05-02", "end-date": "2026-05-09"}
    stub_app.interactions.react_result = {}
    submitted = _params(await phone.press(tier="g"))
    assert (submitted["From"], submitted["To"]) == ("2026-05-02", "2026-05-09")


async def test_an_update_that_keeps_the_review_page_open_redraws_what_the_page_reads_back(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    schema = {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "title": "Kind", "enum": ["a", "b", "c"]},
            "size": {"type": "string", "oneOf": [{"const": "s", "title": "Small"}, {"const": "l", "title": "Large"}]},
            "why": {"type": "string", "visibleWhen": {"field": "kind", "in": ["a", "b"]}},
        },
    }
    pages = [*_input_pages(("kind", "size", "why")), {"title": "Check", "elements": [], "kind": "review"}]
    phone = _Phone(flow_handler, schema, pages)
    stub_app.interactions.react_result = {}
    review = await phone.press(kind="a", size="s", why__0="because")
    assert (review["data"]["size__picked_"], review["data"]["why__shown_"]) == ("Small", True)
    stub_app.interactions.react_result = {"values": {"kind": "c", "size": "l"}, "errors": {"size": "look again"}}
    stayed = await phone.press()
    assert stayed["screen"] == "SCREEN_B"
    assert (stayed["data"]["size__picked_"], stayed["data"]["why__shown_"]) == ("Large", False)
    assert (stayed["data"]["kind__val"], stayed["data"]["size__val"]) == ("c", "l")


async def test_an_advance_to_the_review_page_shows_the_fields_the_update_leaves_shown(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    schema = {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["a", "b", "c"]},
            "why": {"type": "string", "visibleWhen": {"field": "kind", "in": ["a", "b"]}},
        },
    }
    pages = [*_input_pages(("kind", "why")), {"title": "Check", "elements": [], "kind": "review"}]
    phone = _Phone(flow_handler, schema, pages)
    stub_app.interactions.react_result = {"values": {"kind": "c"}}
    review = await phone.press(kind="a", why__0="because")
    assert (review["screen"], review["data"]["why__shown_"]) == ("SCREEN_B", False)


async def test_a_later_page_gets_the_values_its_whole_chain_of_conditions_compares_with(
    flow_env, flow_handler, stub_app: _StubApp, fake_redis: FakeRedis
):
    schema = {
        "type": "object",
        "properties": {
            "n": {"type": "integer", "title": "N"},
            "team": {"type": "string", "title": "Team", "visibleWhen": {"field": "n", "equals": 3}},
            "between": {"type": "string", "title": "Between"},
            "why": {"type": "string", "title": "Why", "visibleWhen": {"field": "team", "in": ["Red", "Blue"]}},
        },
    }
    phone = _Phone(flow_handler, schema, _input_pages(("n", "team"), ("between",), ("why",)))
    stub_app.interactions.react_result = {}
    assert phone.held["team__when_0"] == 3
    # The number was changed after the team was typed: the team is hidden, and the field it shows with it.
    out = await phone.press(n="4", team="Red")
    for screen in phone.screens[1:]:
        assert set(out["data"]) == set(screen["data"])
        # The number is read from its carrier, a text, from here on.
        assert out["data"]["team__when_0"] == "3"
        assert out["data"]["n__val"] == "4"
        if screen is not phone.screens[-1]:
            out = await phone.press()
    submitted = await phone.press(why__0="stale")
    assert "Why" not in _params(submitted)
