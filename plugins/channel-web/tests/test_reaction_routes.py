"""The reaction door — the sibling of the answer door for a reacting form.

It runs the SAME session + cross-origin + question-ownership checks, runs the reaction of the
event and the values filled so far in-process (the ticket held in the stored record, never in
the browser), returns the bare form update, records nothing (the question stays open), and
surfaces a refused reaction loudly.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request
from tai42_contract.channels import ReactionClaim
from tai42_contract.conversations import INBOUND_FORM_MAX_BYTES
from tai42_kit.interactions import CallbackUrlRefusedError

import tai42_channel_web.routes  # noqa: F401  (route registration side-effect)
from tai42_channel_web.channel import WebChannel
from tai42_channel_web.routes.callback_pin import CallbackPrefixUnsetError

from .conftest import (
    _FOREIGN_ORIGIN,
    CALLBACK,
    EXTERNAL_PAGES,
    IDENTITY,
    OTHER_IDENTITY,
    QUESTION_GONE,
    SESSION_TOKEN,
    VISITOR_ID,
    FakeRedis,
    _body,
    _handler,
    _seed_question,
    build_request,
    make_delivery,
    register,
)

pytestmark = pytest.mark.usefixtures("web_env")

_REACT = "/questions/{interaction_id}/react"
_EVENT = {"kind": "field_changed", "field": "colour"}
_VALUES = {"colour": "red"}


def _react_request(
    interaction_id: str = "int-1",
    event: Any = None,
    values: Any = None,
    raw_body: bytes | None = None,
    token: str | None = SESSION_TOKEN,
    **kwargs: Any,
) -> Request:
    json_body = (
        None
        if raw_body is not None
        else {
            "identity": IDENTITY,
            "event": _EVENT if event is None else event,
            "values": _VALUES if values is None else values,
        }
    )
    return build_request(
        path=_REACT.format(interaction_id=interaction_id),
        json_body=json_body,
        raw_body=raw_body,
        path_params={"interaction_id": interaction_id},
        token=token,
        **kwargs,
    )


async def test_a_reaction_runs_in_process_and_returns_the_update(web_env, stub_app, registered_session: FakeRedis):
    # The happy path: the event + values filled so far run the form's reaction, and the
    # validated form update comes back to the visitor as the door's own {"data": <update>}
    # body — the bare update the widget applies.
    await _seed_question()
    update = {"values": {"total": 5}, "options": {"size": [{"value": "m", "label": "Medium"}]}}
    stub_app.channels.react_result = ReactionClaim(update=update)

    resp = await _handler(stub_app, _REACT)(_react_request())

    assert resp.status_code == 200
    assert _body(resp) == {"data": update}
    assert stub_app.channels.react_calls == [
        SimpleNamespace(callback_url=CALLBACK, event=_EVENT, values=_VALUES, locale=None)
    ]
    # Stateless: the record is read, never claimed — the question stays open.
    assert "channel:web:question:int-1" in registered_session.store


async def test_a_reaction_runs_with_the_browser_s_language(web_env, stub_app, registered_session: FakeRedis):
    await _seed_question()

    await _handler(stub_app, _REACT)(_react_request(extra_headers=[(b"accept-language", b"fr-ca,fr;q=0.9")]))

    assert [reacted.locale for reacted in stub_app.channels.react_calls] == ["fr-CA"]


async def test_react_keeps_the_ticket_off_the_browser(web_env, stub_app, registered_session: FakeRedis):
    # The response the browser gets names no ticket: the stored callback_url stays
    # server-side and only the form update is returned.
    await _seed_question()
    stub_app.channels.react_result = ReactionClaim(update={"values": {"x": 1}})

    resp = await _handler(stub_app, _REACT)(_react_request())

    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    assert "ticket-1" not in body
    assert "callback" not in body


async def test_react_without_a_session_cookie_is_401(web_env, stub_app, fake_redis: FakeRedis):
    resp = await _handler(stub_app, _REACT)(_react_request(token=None))
    assert resp.status_code == 401
    assert _body(resp)["code"] == "session_missing"


async def test_react_cross_origin_is_403(web_env, stub_app, registered_session: FakeRedis):
    resp = await _handler(stub_app, _REACT)(_react_request(extra_headers=_FOREIGN_ORIGIN))
    assert resp.status_code == 403
    assert _body(resp)["code"] == "origin_mismatch"


async def test_react_unconfigured_store_is_501(no_web_env, stub_app):
    resp = await _handler(stub_app, _REACT)(_react_request())
    assert resp.status_code == 501


async def test_react_from_another_conversation_is_404_and_runs_nothing(
    web_env, stub_app, registered_session: FakeRedis
):
    # A reaction is reachable only from the conversation the form was asked in; a foreign
    # one is reported as not found and never run, exactly as the answer door refuses.
    await _seed_question(address="other-visitor-id")
    resp = await _handler(stub_app, _REACT)(_react_request())
    assert resp.status_code == 404
    assert _body(resp) == QUESTION_GONE
    assert stub_app.channels.react_calls == []


async def test_react_unknown_question_is_404(web_env, stub_app, registered_session: FakeRedis):
    resp = await _handler(stub_app, _REACT)(_react_request())
    assert resp.status_code == 404
    assert _body(resp) == QUESTION_GONE
    assert stub_app.channels.react_calls == []


@pytest.mark.parametrize("page", EXTERNAL_PAGES)
async def test_a_reaction_on_an_external_question_is_404_and_runs_nothing(
    web_env, stub_app, registered_session: FakeRedis, caplog, page
):
    await WebChannel().deliver(make_delivery(answer_format="external", callback_url=page))
    with caplog.at_level("ERROR"):
        resp = await _handler(stub_app, _REACT)(_react_request())
    assert resp.status_code == 404
    assert _body(resp) == QUESTION_GONE
    assert stub_app.channels.react_calls == []
    assert "channel:web:question:int-1" in registered_session.store
    assert [r for r in caplog.records if r.levelname == "ERROR"] == []


async def test_react_missing_keys_is_400(web_env, stub_app, registered_session: FakeRedis):
    await _seed_question()
    resp = await _handler(stub_app, _REACT)(
        _react_request(raw_body=json.dumps({"identity": IDENTITY, "event": _EVENT}).encode())
    )
    assert resp.status_code == 400
    assert "'event' and 'values'" in _body(resp)["error"]
    assert stub_app.channels.react_calls == []


@pytest.mark.parametrize("event", [{"no": "kind"}, "notobject", {"kind": "  "}])
async def test_react_bad_event_shape_is_422(web_env, stub_app, registered_session: FakeRedis, event):
    await _seed_question()
    resp = await _handler(stub_app, _REACT)(_react_request(event=event))
    assert resp.status_code == 422
    assert stub_app.channels.react_calls == []


async def test_react_oversized_values_is_422(web_env, stub_app, registered_session: FakeRedis):
    await _seed_question()
    resp = await _handler(stub_app, _REACT)(_react_request(values={"blob": "x" * (33 * 1024)}))
    assert resp.status_code == 422
    assert f"over the {INBOUND_FORM_MAX_BYTES} allowed" in _body(resp)["error"]
    assert stub_app.channels.react_calls == []


async def test_a_reaction_naming_no_chat_is_422(web_env, stub_app, registered_session: FakeRedis):
    await _seed_question()
    body = json.dumps({"event": _EVENT, "values": _VALUES}).encode()
    resp = await _handler(stub_app, _REACT)(_react_request(raw_body=body))
    assert resp.status_code == 422
    assert "identity" in _body(resp)["error"]
    assert stub_app.channels.react_calls == []


async def test_a_refused_reaction_is_400_with_its_reason(web_env, stub_app, registered_session: FakeRedis):
    await _seed_question()
    stub_app.channels.react_result = ReactionClaim(refused="nope")
    resp = await _handler(stub_app, _REACT)(_react_request())
    assert resp.status_code == 400
    # The reason rides twice: as the line a plain client shows, and as the ``reason`` the
    # widget fills into the caller's could-not-update sentence.
    assert _body(resp) == {"error": "nope", "reason": "nope"}


async def test_a_failed_reaction_is_500_with_its_sentence_and_no_reason(
    web_env, stub_app, registered_session: FakeRedis
):
    await _seed_question()
    stub_app.channels.react_result = ReactionClaim(failed="No update.")
    resp = await _handler(stub_app, _REACT)(_react_request())
    assert resp.status_code == 500
    assert _body(resp) == {"error": "No update."}


async def test_react_on_a_question_no_longer_open_is_the_uniform_404(
    web_env, stub_app, registered_session: FakeRedis, caplog: pytest.LogCaptureFixture
):
    await _seed_question()
    stub_app.channels.react_result = ReactionClaim(gone=True)
    with caplog.at_level("INFO"):
        resp = await _handler(stub_app, _REACT)(_react_request())
    assert resp.status_code == 404
    assert _body(resp) == QUESTION_GONE
    (line,) = [r.getMessage() for r in caplog.records if "no longer open" in r.getMessage()]
    assert "int-1" in line


async def test_a_reaction_that_raises_is_raised(web_env, stub_app, registered_session: FakeRedis):
    await _seed_question()
    stub_app.channels.react_error = ConnectionError("the store is away")
    with pytest.raises(ConnectionError):
        await _handler(stub_app, _REACT)(_react_request())


async def test_an_empty_update_is_the_answer_of_a_reaction_that_changed_nothing(
    web_env, stub_app, registered_session: FakeRedis
):
    await _seed_question()
    stub_app.channels.react_result = ReactionClaim(update={})
    resp = await _handler(stub_app, _REACT)(_react_request())
    assert resp.status_code == 200
    assert _body(resp) == {"data": {}}


async def test_react_invalid_json_body_is_400(web_env, stub_app, registered_session: FakeRedis):
    resp = await _handler(stub_app, _REACT)(_react_request(raw_body=b"{bad"))
    assert resp.status_code == 400
    assert stub_app.channels.react_calls == []


async def test_react_from_a_session_on_another_route_is_401(web_env, stub_app, fake_redis: FakeRedis):
    # A session minted on another web route is no session of the chat the body names, even
    # under that chat's own cookie name — the rule every door enforces.
    register(fake_redis, SESSION_TOKEN, VISITOR_ID, OTHER_IDENTITY)
    await _seed_question()
    resp = await _handler(stub_app, _REACT)(_react_request())
    assert resp.status_code == 401
    assert _body(resp)["code"] == "session_missing"
    assert stub_app.channels.react_calls == []


def test_web_channel_advertises_form_reaction():
    from tai42_channel_web.channel import WebChannel

    assert WebChannel.supports_form_reaction is True
    assert WebChannel.supports_form_date_time is True


async def test_a_reaction_to_a_stored_callback_outside_the_platform_prefix_is_refused(
    web_env, stub_app, registered_session: FakeRedis
):
    # A poisoned record is refused before any reaction runs, and the raise answers 500.
    await _seed_question(callback_url="https://evil.example/api/interactions/callback/ticket-1")
    with pytest.raises(CallbackUrlRefusedError):
        await _handler(stub_app, _REACT)(_react_request())
    assert stub_app.channels.react_calls == []


async def test_a_reaction_with_no_platform_callback_prefix_is_refused(web_env, stub_app, registered_session: FakeRedis):
    stub_app.interactions.prefix = None
    await _seed_question()
    with pytest.raises(CallbackPrefixUnsetError):
        await _handler(stub_app, _REACT)(_react_request())
    assert stub_app.channels.react_calls == []
