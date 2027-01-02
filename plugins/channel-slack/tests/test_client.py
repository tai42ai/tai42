"""The Web API client: each call's payload and token, its failures, and the refusals written on the connection."""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from tai42_contract.channels import ChannelInputError
from tai42_contract.connectors.service import ConnectionConflictError

from tai42_channel_slack import client
from tai42_channel_slack.client import (
    PostedMessage,
    SlackCallError,
    add_reaction,
    auth_revoke,
    auth_test,
    file_info,
    open_modal_view,
    post_ephemeral,
    post_message,
    update_modal_view,
    user_time_zone,
)

from .conftest import TEST_BOT_TOKEN, TEST_CONNECTION_ID, make_bot

pytestmark = pytest.mark.usefixtures("slack_env")

_BLOCKS: list[dict[str, Any]] = [{"type": "divider"}]
_VIEW = {"type": "modal"}


def _answer(**body: Any) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, **body})


def _refusal(error: str) -> httpx.Response:
    return httpx.Response(200, json={"ok": False, "error": error})


def _sent(request: httpx.Request) -> tuple[str, str, str]:
    return request.method, str(request.url), request.headers["Authorization"]


@pytest.mark.parametrize(
    ("call", "method", "payload", "answer", "result"),
    [
        pytest.param(
            lambda: post_message(make_bot(), "C1", "hi", _BLOCKS),
            "chat.postMessage",
            {"channel": "C1", "text": "hi", "blocks": _BLOCKS, "parse": "none"},
            _answer(channel="D9", ts="1.2"),
            PostedMessage(channel="D9", ts="1.2"),
            id="post-message",
        ),
        pytest.param(
            lambda: post_ephemeral(make_bot(), "C1", "U1", "hi", _BLOCKS),
            "chat.postEphemeral",
            {"channel": "C1", "user": "U1", "text": "hi", "blocks": _BLOCKS, "parse": "none"},
            _answer(message_ts="1.2"),
            None,
            id="post-ephemeral-names-no-thread",
        ),
        pytest.param(
            lambda: add_reaction(make_bot(), "C1", "1.2", "thumbsup"),
            "reactions.add",
            {"channel": "C1", "name": "thumbsup", "timestamp": "1.2"},
            _answer(),
            None,
            id="add-reaction",
        ),
        pytest.param(
            lambda: open_modal_view(make_bot(), "trg-1", _VIEW),
            "views.open",
            {"trigger_id": "trg-1", "view": _VIEW},
            _answer(view={"id": "V1"}),
            "V1",
            id="open-view",
        ),
        pytest.param(
            lambda: update_modal_view(make_bot(), "V1", _VIEW),
            "views.update",
            {"view_id": "V1", "view": _VIEW},
            _answer(view={"id": "V1"}),
            None,
            id="update-view-with-no-hash",
        ),
    ],
)
async def test_a_call_posts_its_payload_with_the_bots_token(http_script, call, method, payload, answer, result):
    http_script.results.append(answer)

    assert await call() == result

    (request,) = http_script.requests
    assert _sent(request) == ("POST", f"https://slack.com/api/{method}", f"Bearer {TEST_BOT_TOKEN}")
    assert json.loads(request.content) == payload


@pytest.mark.parametrize(
    ("call", "url", "answer", "result"),
    [
        pytest.param(
            lambda: user_time_zone(make_bot(), "U1"),
            "https://slack.com/api/users.info?user=U1",
            _answer(user={"tz": "Asia/Tokyo"}),
            "Asia/Tokyo",
            id="time-zone",
        ),
        pytest.param(
            lambda: user_time_zone(make_bot(), "U1"),
            "https://slack.com/api/users.info?user=U1",
            _answer(user={"tz": ""}),
            None,
            id="an-account-with-no-zone",
        ),
        pytest.param(
            lambda: file_info(make_bot(), "F1"),
            "https://slack.com/api/files.info?file=F1",
            _answer(file={"id": "F1", "name": "a.png"}),
            {"id": "F1", "name": "a.png"},
            id="file",
        ),
    ],
)
async def test_a_read_names_its_subject_with_the_bots_token(http_script, call, url, answer, result):
    http_script.results.append(answer)

    assert await call() == result

    (request,) = http_script.requests
    assert _sent(request) == ("GET", url, f"Bearer {TEST_BOT_TOKEN}")


@pytest.mark.parametrize(("call", "method"), [(auth_test, "auth.test"), (auth_revoke, "auth.revoke")])
@pytest.mark.parametrize("answer", [{"ok": True, "team_id": "T1"}, {"ok": False, "error": "invalid_auth"}])
async def test_a_tokens_own_call_hands_back_slacks_answer(http_script, connectors, call, method, answer):
    http_script.results.append(httpx.Response(200, json=answer))

    assert await call(SecretStr("xoxb-pasted")) == answer

    (request,) = http_script.requests
    assert _sent(request) == ("POST", f"https://slack.com/api/{method}", "Bearer xoxb-pasted")
    assert connectors.errors == []


@pytest.mark.parametrize(
    ("result", "match"),
    [
        pytest.param(httpx.ConnectError("boom"), "views.open transport failure", id="transport"),
        pytest.param(httpx.Response(502, json={"ok": False}), "views.open returned HTTP 502", id="non-200"),
        pytest.param(httpx.Response(200, text="not json"), "views.open returned a non-JSON body", id="non-json"),
        pytest.param(httpx.Response(200, json=[]), "no JSON object", id="no-object"),
    ],
)
async def test_a_call_slack_did_not_answer_carries_no_error_word(http_script, connectors, result, match):
    http_script.results.append(result)

    with pytest.raises(SlackCallError, match=match) as raised:
        await open_modal_view(make_bot(), "trg-1", _VIEW)

    assert raised.value.error is None
    assert connectors.errors == []


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        pytest.param(
            {"json": {"ok": False, "error": "service_unavailable", "needed": "x"}},
            ": error='service_unavailable' needed='x'",
            id="slacks-error",
        ),
        pytest.param({"json": {"ok": False}}, "", id="no-error-field"),
        pytest.param({"json": ["busy"]}, "", id="no-object"),
        pytest.param({"text": "<html>down</html>\n"}, "", id="a-page"),
        pytest.param({}, "", id="empty"),
    ],
)
async def test_a_status_other_than_200_raises_with_the_status_and_slacks_code_words(http_script, answer, said):
    http_script.results.append(httpx.Response(503, **answer))

    with pytest.raises(SlackCallError) as raised:
        await auth_test(SecretStr("xoxb-pasted"))

    assert str(raised.value) == f"auth.test returned HTTP 503{said}"


@pytest.mark.parametrize("error", ["invalid_auth", "token_revoked", "account_inactive", "token_expired"])
async def test_a_refused_token_is_written_on_the_connection_and_the_call_still_fails(http_script, connectors, error):
    http_script.results.append(_refusal(error))

    with pytest.raises(SlackCallError, match=error) as raised:
        await post_message(make_bot(), "C1", "hi", _BLOCKS)

    assert raised.value.error == error
    assert connectors.errors == [(TEST_CONNECTION_ID, error)]


@pytest.mark.parametrize("error", ["channel_not_found", "ratelimited", "missing_scope", "internal_error"])
async def test_any_other_error_writes_nothing(http_script, connectors, error):
    http_script.results.append(_refusal(error))

    with pytest.raises(SlackCallError) as raised:
        await post_message(make_bot(), "C1", "hi", _BLOCKS)

    assert raised.value.error == error
    assert connectors.errors == []


async def test_a_reaction_name_slack_does_not_take_is_an_input_refusal_in_slacks_words(http_script):
    http_script.results.append(_refusal("invalid_name"))

    with pytest.raises(ChannelInputError, match=r"reactions\.add failed: error='invalid_name'"):
        await add_reaction(make_bot(), "C1", "1.2", "no_such_emoji")


@pytest.mark.parametrize("error", ["already_reacted", "message_not_found", "missing_scope"])
async def test_any_other_refusal_of_a_reaction_stays_a_failed_call(http_script, error):
    http_script.results.append(_refusal(error))

    with pytest.raises(SlackCallError) as raised:
        await add_reaction(make_bot(), "C1", "1.2", "thumbsup")

    assert raised.value.error == error


async def test_a_refusal_on_a_revoked_connection_stays_the_calls_answer(http_script, connectors):
    connectors.write_failure = ConnectionConflictError("connection is revoked")
    http_script.results.append(_refusal("token_revoked"))

    with pytest.raises(SlackCallError, match="token_revoked"):
        await post_message(make_bot(), "C1", "hi", _BLOCKS)


@pytest.mark.parametrize(
    ("call", "answer", "match"),
    [
        pytest.param(
            lambda: post_message(make_bot(), "C1", "hi", _BLOCKS), _answer(ts="1.2"), "no channel", id="no-channel"
        ),
        pytest.param(lambda: post_message(make_bot(), "C1", "hi", _BLOCKS), _answer(channel="C1"), "no ts", id="no-ts"),
        pytest.param(lambda: open_modal_view(make_bot(), "t", _VIEW), _answer(), "no view id", id="no-view"),
        pytest.param(lambda: file_info(make_bot(), "F1"), _answer(), "no file", id="no-file"),
    ],
)
async def test_an_ok_answer_without_what_was_asked_raises(http_script, call, answer, match):
    http_script.results.append(answer)

    with pytest.raises(SlackCallError, match=match):
        await call()


async def test_the_time_zone_without_its_scope_is_none_and_names_the_permission(http_script, caplog):
    http_script.results.append(_refusal("missing_scope"))

    with caplog.at_level(logging.ERROR):
        assert await user_time_zone(make_bot(), "U1") is None

    assert "users:read" in caplog.text


async def test_a_time_zone_read_slack_does_not_answer_in_time_raises(monkeypatch, stub_app):
    class _Silent:
        async def get(self, *args: Any, **kwargs: Any) -> None:
            await asyncio.sleep(30)

    monkeypatch.setattr(client, "_USER_TIME_ZONE_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setitem(stub_app.clients.by_class, client.HttpxClient, _Silent())

    with pytest.raises(SlackCallError, match=r"users.info gave no answer within 0.01 seconds"):
        await user_time_zone(make_bot(), "U1")


@pytest.mark.parametrize("status", [200, 400])
@pytest.mark.parametrize(
    ("method", "call"),
    [
        ("chat.postMessage", lambda bot: post_message(bot, "C1", "typed-by-a-person", _BLOCKS)),
        ("views.update", lambda bot: update_modal_view(bot, "V1", _VIEW)),
    ],
    ids=["a message", "a form"],
)
async def test_a_refused_call_names_the_place_and_not_what_was_sent(http_script, method, call, status):
    messages = [
        "[ERROR] unsupported value: typed-by-a-person [json-pointer:/blocks/0/text/text]",
        "[ERROR] typed-by-a-person",
        "[ERROR] must be a string: [json-pointer:/typed-by-a-person] was sent",
    ]
    answer = {"ok": False, "error": "invalid_arguments", "response_metadata": {"messages": messages}}
    http_script.results.append(httpx.Response(status, json=answer))

    with pytest.raises(SlackCallError) as raised:
        await call(make_bot())

    assert "error='invalid_arguments' at=[\"/blocks/0/text/text\"]" in str(raised.value)
    assert str(raised.value).startswith(method)
    assert "typed-by-a-person" not in "".join(traceback.format_exception(raised.value))


async def test_a_page_in_place_of_slacks_answer_is_not_quoted(http_script):
    http_script.results.append(httpx.Response(502, text="<p>typed-by-a-person</p>"))

    with pytest.raises(SlackCallError) as raised:
        await post_message(make_bot(), "C1", "typed-by-a-person", _BLOCKS)

    assert str(raised.value) == "chat.postMessage returned HTTP 502"
