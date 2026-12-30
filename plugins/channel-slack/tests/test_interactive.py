"""The interactivity door: its signature auth, the act each payload is handed to and as which bot, and the
opening of a form. Every request is signed with the test secret over the raw FORM-ENCODED body
(``payload=<json>``), so the flow always crosses real verification first."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
from starlette.responses import JSONResponse, Response
from tai42_contract.channels import ChannelDeliveryError, InboundAnswerOutcome

from tai42_channel_slack.blocks import LINK_ACTION_PREFIX, SELECT_ACTION_PREFIX
from tai42_channel_slack.connection import SlackBot
from tai42_channel_slack.correlation import (
    QuestionRecord,
    ViewRecord,
    get_view,
    open_view,
    release_question,
    save_view,
    store_correlation,
    thread_key,
)
from tai42_channel_slack.form_blocks import FIELD_ACTION_ID
from tai42_channel_slack.form_views import unavailable_view
from tai42_channel_slack.forms import (
    BACK_ACTION_ID,
    FORM_OPEN_ACTION_ID,
    FORM_SUBMIT_CALLBACK_ID,
    encode_open_value,
    fields_view,
)
from tai42_channel_slack.inbound import interactive
from tai42_channel_slack.inbound.interactive import slack_interactive

from .conftest import (
    TEST_BOT_TOKEN,
    TEST_SIGNING_SECRET,
    TEST_WORKSPACE_ID,
    body_json,
    make_bot,
    make_connection,
    make_interactive_body,
    make_request,
    signed_headers,
    signed_interactive_request,
)
from .form_modal import (
    INTERACTION_ID,
    OpenModal,
    make_question,
    post_question,
    slack_views,
    work,
)

pytestmark = pytest.mark.usefixtures("slack_env", "connectors")

_CHANNEL = "C0ELSEWHERE"
_PLATFORM_LINE = "This question is no longer available."

_PROPERTIES: dict[str, Any] = {
    "full_name": {"type": "string", "title": "Full name"},
    "count": {"type": "integer"},
}
_CONDITIONAL: dict[str, Any] = {
    "kind": {"type": "string", "enum": ["a", "b"]},
    "detail": {"type": "string", "visibleWhen": {"field": "kind", "equals": "a"}},
}
_MOMENT = {"at": {"type": "string", "format": "date-time"}}


async def _ask_form(properties: dict[str, Any] | None = None, **parts: Any) -> QuestionRecord:
    question = make_question(properties or _PROPERTIES, **parts)
    await post_question(question)
    return question


def _tap(action_id: str, value: str = "", **payload: Any) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "trigger_id": "trg-1",
        "team": {"id": TEST_WORKSPACE_ID},
        "user": {"id": "U1"},
        "container": {"type": "message", "message_ts": "123.456", "channel_id": _CHANNEL},
        "actions": [{"action_id": action_id, "action_ts": "1700.1", "value": value}],
        **payload,
    }


def _open_tap(unavailable: str | None = None, **payload: Any) -> dict[str, Any]:
    return _tap(FORM_OPEN_ACTION_ID, encode_open_value(INTERACTION_ID, unavailable), **payload)


def _opened(view_id: str = "V1") -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "view": {"id": view_id}})


async def _send(payload: dict[str, Any]) -> Response:
    return await slack_interactive(signed_interactive_request(payload))


async def _view(view_id: str) -> ViewRecord:
    view = await get_view(view_id)
    assert view is not None
    return view


# -- transport auth -----------------------------------------------------------


async def test_unsigned_request_is_401(fake_redis):
    response = await slack_interactive(make_request(make_interactive_body(_open_tap()), {}))
    assert response.status_code == 401
    assert body_json(response) == {"error": "signature verification failed"}


async def test_unset_signing_secret_is_500(no_slack_env):
    response = await _send(_open_tap())
    assert response.status_code == 500
    assert body_json(response) == {"error": "channel misconfigured"}


async def test_oversized_body_is_413():
    response = await slack_interactive(make_request(b"x" * (1 * 1024 * 1024 + 1), {}))
    assert response.status_code == 413


@pytest.mark.parametrize("body", [b"nothing=here", b"\x80\x81\x82", urlencode({"payload": "not-json"}).encode()])
async def test_a_body_without_a_json_payload_field_is_400(body: bytes):
    response = await slack_interactive(make_request(body, signed_headers(body, TEST_SIGNING_SECRET)))
    assert response.status_code == 400
    assert body_json(response) == {"error": "body must carry a JSON payload field"}


# -- which act, as which bot --------------------------------------------------


@pytest.fixture
def acts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, SlackBot]]:
    """The acts handed on, each by its name and the bot it was handed to."""
    handed: list[tuple[str, SlackBot]] = []

    def record(name: str) -> Any:
        async def act(bot: SlackBot, payload: Mapping[str, Any]) -> Response:
            handed.append((name, bot))
            return JSONResponse({"status": name})

        return act

    for name in ("open_form", "field_changed", "back_pressed", "option_tapped", "form_submitted"):
        monkeypatch.setattr(interactive, name, record(name))
    return handed


@pytest.mark.parametrize(
    ("action_id", "name"),
    [
        (FORM_OPEN_ACTION_ID, "open_form"),
        (FIELD_ACTION_ID, "field_changed"),
        (BACK_ACTION_ID, "back_pressed"),
        (f"{SELECT_ACTION_PREFIX}1", "option_tapped"),
    ],
)
async def test_an_action_is_handed_to_its_act_as_the_bot_of_the_payloads_workspace(acts, action_id: str, name: str):
    response = await _send(_tap(action_id))

    assert body_json(response) == {"status": name}
    assert acts == [(name, make_bot())]


@pytest.mark.parametrize("payload", [{"type": "shortcut"}, _tap("some_other_button"), _tap(f"{LINK_ACTION_PREFIX}0")])
async def test_what_submits_nothing_is_acked_and_ignored(acts, payload: dict[str, Any]):
    response = await _send(payload)

    assert response.status_code == 200
    assert body_json(response) == {"status": "ignored"}
    assert acts == []


@pytest.mark.parametrize(
    ("team", "logged"),
    [({"id": "T0STRANGER"}, "workspace T0STRANGER has no connection"), (None, "names no workspace")],
)
async def test_an_action_of_a_workspace_with_no_connection_is_dropped_and_logged(acts, caplog, team: Any, logged: str):
    response = await _send(_open_tap(team=team))

    assert response.status_code == 200
    assert body_json(response) == {"status": "ignored"}
    assert acts == []
    assert logged in caplog.text


async def test_an_action_of_a_refused_connection_is_dropped_and_logged(acts, connectors, caplog):
    connectors.refuse("connection is revoked")

    response = await _send(_open_tap())

    assert body_json(response) == {"status": "ignored"}
    assert acts == []
    assert "connection is revoked" in caplog.text


# -- a form's Submit ----------------------------------------------------------


def _submission(callback_id: str = FORM_SUBMIT_CALLBACK_ID, unavailable: str | None = None) -> dict[str, Any]:
    metadata = {"id": INTERACTION_ID} | ({"unavailable": unavailable} if unavailable is not None else {})
    return {
        "type": "view_submission",
        # The person's own workspace, another company's in a shared channel.
        "team": {"id": "T0STRANGER"},
        "user": {"id": "U1"},
        "view": {
            "id": "V1",
            "callback_id": callback_id,
            "title": {"type": "plain_text", "text": "Tell us"},
            "close": {"type": "plain_text", "text": "Not now"},
            "private_metadata": json.dumps(metadata),
            "state": {"values": {}},
        },
    }


async def test_a_submit_is_served_by_the_workspace_its_form_was_opened_under(
    fake_redis, http_script, connectors, monkeypatch
):
    connectors.connections["other"] = make_connection("other", "T0STRANGER", "U0OTHER", "xoxb-other")
    await _ask_form()
    http_script.results.append(_opened())
    await _send(_open_tap())
    served: list[SlackBot] = []

    async def submitted(bot: SlackBot, payload: Mapping[str, Any]) -> Response:
        served.append(bot)
        return JSONResponse({})

    monkeypatch.setattr(interactive, "form_submitted", submitted)

    await _send(_submission())

    assert served == [make_bot()]


@pytest.mark.parametrize("unavailable", [None, "Too late, thank you."])
async def test_a_submit_of_a_question_that_is_over_draws_so_in_its_place(fake_redis, acts, unavailable: str | None):
    submission = _submission(unavailable=unavailable)

    response = await _send(submission)

    drawn = body_json(response)
    assert drawn == {"response_action": "update", "view": unavailable_view(submission["view"])}
    assert (unavailable or _PLATFORM_LINE) in json.dumps(drawn)
    assert acts == []


async def test_a_submit_whose_connection_is_refused_is_dropped_and_logged(
    fake_redis, http_script, connectors, monkeypatch, caplog
):
    await _ask_form()
    http_script.results.append(_opened())
    await _send(_open_tap())
    connectors.refuse("connection is revoked")

    response = await _send(_submission())

    assert body_json(response) == {"status": "ignored"}
    assert "connection is revoked" in caplog.text


async def test_a_submit_of_another_view_is_ignored(fake_redis, acts):
    response = await _send(_submission(callback_id="someone_elses"))

    assert body_json(response) == {"status": "ignored"}
    assert acts == []


# -- the acts of an open form, through the door --------------------------------


async def test_a_change_a_review_its_back_button_and_the_submit_run_through_the_door(fake_redis, stub_app, channels):
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    fields = [{"kind": "field", "name": name} for name in _CONDITIONAL]
    pages = [{"title": "One", "elements": fields}, {"title": "Check", "kind": "review", "elements": []}]
    question = await _ask_form(_CONDITIONAL, pages=pages)
    async with slack_views(stub_app) as slack:
        modal = await OpenModal.open(slack, question)

        async def act(payload: dict[str, Any]) -> Response:
            response = await _send({**payload, "team": {"id": TEST_WORKSPACE_ID}})
            assert response.status_code == 200
            await work(response)
            return response

        modal.enter("kind", "a")
        await act(modal.change("kind"))
        assert modal.fields == ["kind/0", "detail/0"]

        modal.enter("detail", "blue")
        modal.show(body_json(await act(modal.submit()))["view"])
        assert modal.fields == []

        await act(modal.back())
        assert modal.fields == ["kind/0", "detail/0"]
        assert modal.entry("detail") == "blue"

        modal.show(body_json(await act(modal.submit()))["view"])
        assert (await act(modal.submit())).body == b""

    (call,) = channels.inbound_calls
    assert (call.correlation_key, call.answer) == (INTERACTION_ID, {"kind": "a", "detail": "blue"})


# -- the open -----------------------------------------------------------------


async def test_the_open_draws_the_question_and_holds_the_view_under_slacks_id(fake_redis, http_script):
    question = await _ask_form(
        values={"full_name": "Ada"},
        display={"note": "Hello"},
        wording={"form": {"cancel": "Not now", "title": "Tell us", "submit": "Send it"}},
    )
    http_script.results.append(_opened("V9"))

    response = await _send(_open_tap())

    assert body_json(response) == {"status": "opened"}
    view = await _view("V9")
    assert view == ViewRecord(
        view_id="V9",
        workspace_id=TEST_WORKSPACE_ID,
        interaction_id=INTERACTION_ID,
        stage="fields",
        values={"full_name": "Ada"},
        options={},
        display={"note": "Hello"},
        lines=(),
        counts={"full_name": 0, "count": 0},
        time_zone=None,
        paints=0,
    )
    (request,) = http_script.requests
    assert str(request.url) == "https://slack.com/api/views.open"
    assert request.headers["Authorization"] == f"Bearer {TEST_BOT_TOKEN}"
    sent = json.loads(request.content)
    assert sent == {"trigger_id": "trg-1", "view": fields_view(question, view)}
    assert [sent["view"][part]["text"] for part in ("title", "submit", "close")] == ["Tell us", "Send it", "Not now"]


@pytest.mark.parametrize("values", [{}, {"detail": "known"}])
async def test_a_form_opens_without_the_field_its_condition_hides_and_keeps_that_fields_value(
    fake_redis, http_script, values: dict[str, Any]
):
    await _ask_form(_CONDITIONAL, values=values)
    http_script.results.append(_opened())

    await _send(_open_tap())

    drawn = json.loads(http_script.requests[0].content)["view"]["blocks"]
    assert [block["block_id"] for block in drawn if block["type"] == "input"] == ["kind/0"]
    assert (await _view("V1")).values == values


async def test_two_people_who_open_one_form_hold_a_view_each(fake_redis, http_script):
    await _ask_form(values={"full_name": "Ada"})
    http_script.results += [_opened("V1"), _opened("V2")]
    await _send(_open_tap())
    first = await _view("V1")
    assert await save_view(replace(first, values={"full_name": "Bob"}))

    await _send(_open_tap(user={"id": "U2"}))

    assert (await _view("V1")).values == {"full_name": "Bob"}
    assert (await _view("V2")).values == {"full_name": "Ada"}


@pytest.mark.parametrize(
    ("caller", "drawn"),
    [
        (None, _PLATFORM_LINE),
        ("Closed on <Friday> & over", "Closed on &lt;Friday&gt; &amp; over"),
    ],
)
async def test_a_tap_on_a_form_that_is_over_is_told_so_in_the_conversation(
    fake_redis, http_script, caller: str | None, drawn: str
):
    await _ask_form()
    await release_question(INTERACTION_ID)
    http_script.results.append(httpx.Response(200, json={"ok": True}))

    response = await _send(_open_tap(caller))

    assert response.status_code == 200
    (request,) = http_script.requests
    assert request.url.path == "/api/chat.postEphemeral"
    assert json.loads(request.content) == {
        "channel": _CHANNEL,
        "user": "U1",
        "text": drawn,
        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": drawn, "verbatim": True}}],
        "parse": "none",
    }


async def test_a_tap_on_a_select_question_that_is_over_is_told_so_and_enters_no_conversation(
    fake_redis, http_script, channels, stub_conversations
):
    key = thread_key(TEST_WORKSPACE_ID, _CHANNEL, "123.456")
    await store_correlation(key, "http://gateway/callback/1", "int-1", datetime.now(UTC) + timedelta(minutes=10))
    await release_question("int-1")
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    http_script.results.append(httpx.Response(200, json={"ok": True}))

    await _send(_tap(f"{SELECT_ACTION_PREFIX}1", "blue"))

    (request,) = http_script.requests
    assert json.loads(request.content)["text"] == _PLATFORM_LINE
    assert channels.inbound_calls == []
    assert stub_conversations.accept_calls == []


async def test_a_failed_open_raises_slacks_words_and_holds_no_view(fake_redis, http_script):
    await _ask_form()
    http_script.results.append(httpx.Response(200, json={"ok": False, "error": "expired_trigger_id"}))

    with pytest.raises(ChannelDeliveryError, match="expired_trigger_id"):
        await _send(_open_tap())

    assert [key for key in fake_redis.store if key.startswith("channel:slack:view:")] == []


async def test_a_question_that_ends_while_its_form_opens_holds_no_view(fake_redis, http_script, monkeypatch):
    await _ask_form()
    http_script.results.append(_opened())

    async def ended_meanwhile(record: ViewRecord) -> None:
        await release_question(INTERACTION_ID)
        await open_view(record)

    monkeypatch.setattr("tai42_channel_slack.inbound.form_open.open_view", ended_meanwhile)

    await _send(_open_tap())

    assert await get_view("V1") is None


# -- the zone a form's moments are entered in ---------------------------------


async def _zone_opened_in(http_script, person: Any, asked: str | None) -> str | None:
    """The zone the view holds once it opened with the scripted ``users.info`` answer."""
    await _ask_form(_MOMENT, time_zone=asked)
    http_script.results += [person, _opened()]

    await _send(_open_tap())

    info, opened = http_script.requests
    assert info.method == "GET"
    assert str(info.url) == "https://slack.com/api/users.info?user=U1"
    assert info.headers["Authorization"] == f"Bearer {TEST_BOT_TOKEN}"
    assert opened.url.path == "/api/views.open"
    return (await _view("V1")).time_zone


@pytest.mark.parametrize(
    ("user", "asked", "zone"),
    [
        ({"tz": "Asia/Tokyo"}, "Asia/Jerusalem", "Asia/Tokyo"),
        ({"tz": "Asia/Tokyo"}, None, "Asia/Tokyo"),
        ({}, "Asia/Jerusalem", "Asia/Jerusalem"),
        ({"tz": None}, "Asia/Jerusalem", "Asia/Jerusalem"),
        ({"tz": ""}, None, None),
    ],
)
async def test_a_form_with_a_date_and_time_opens_in_the_persons_own_zone(
    fake_redis, http_script, user: dict[str, Any], asked: str | None, zone: str | None
):
    person = httpx.Response(200, json={"ok": True, "user": {"id": "U1", **user}})
    assert await _zone_opened_in(http_script, person, asked) == zone


async def test_a_form_that_asks_no_moment_keeps_the_questions_zone_and_reads_no_account(fake_redis, http_script):
    await _ask_form(time_zone="Asia/Jerusalem")
    http_script.results.append(_opened())

    await _send(_open_tap())

    assert len(http_script.requests) == 1
    assert (await _view("V1")).time_zone == "Asia/Jerusalem"


async def test_an_app_without_the_users_scope_opens_the_form_and_logs_the_scope_to_approve(
    fake_redis, http_script, caplog
):
    refused = httpx.Response(200, json={"ok": False, "error": "missing_scope", "needed": "users:read"})
    assert await _zone_opened_in(http_script, refused, "Asia/Jerusalem") == "Asia/Jerusalem"
    assert "'users:read'" in caplog.text


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (
            httpx.Response(200, json={"ok": False, "error": "user_not_found"}),
            "users.info failed: error='user_not_found'",
        ),
        (httpx.Response(503, text="try later"), "users.info returned HTTP 503: try later"),
        (httpx.Response(200, text="<html>"), "users.info returned a non-JSON body"),
        (httpx.ConnectError("no route"), "users.info transport failure: no route"),
    ],
)
async def test_any_other_failure_to_read_the_zone_fails_the_opening(fake_redis, http_script, answer, message: str):
    await _ask_form(_MOMENT, time_zone="Asia/Jerusalem")
    http_script.results.append(answer)
    with pytest.raises(ChannelDeliveryError, match=re.escape(message)):
        await _send(_open_tap())
    assert len(http_script.requests) == 1


async def _never(*_args: Any, **_kwargs: Any) -> httpx.Response:
    await asyncio.sleep(30)
    raise AssertionError


async def test_a_zone_that_does_not_come_in_time_fails_the_opening(fake_redis, http_script, monkeypatch):
    monkeypatch.setattr("tai42_channel_slack.client._USER_TIME_ZONE_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(httpx.AsyncClient, "get", _never)
    await _ask_form(_MOMENT)
    with pytest.raises(ChannelDeliveryError, match=r"users\.info gave no answer within 0\.01 seconds"):
        await _send(_open_tap())
