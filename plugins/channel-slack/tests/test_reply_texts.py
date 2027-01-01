"""The text a person reads at each reply of the channel, through the interactivity door.

It is the text the workspace's route sets for the conversation's language, else the platform's own.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from starlette.responses import Response
from tai42_contract.channels import InboundAnswerOutcome
from tai42_contract.interactions import FormReactionError, FormShapeError, FormShapeKind
from tai42_kit.clients.impl.http import HttpxClient

from tai42_channel_slack.channel import SlackChannel
from tai42_channel_slack.correlation import release_question
from tai42_channel_slack.inbound.interactive import slack_interactive

from .conftest import TEST_WORKSPACE_ID, body_json, make_delivery, signed_interactive_request
from .form_modal import CONVERSATION, INTERACTION_ID, OpenModal, SlackViews, make_question, post_question, work

pytestmark = pytest.mark.usefixtures("slack_env", "connectors", "fake_redis")

_ROUTE_TEXTS = {
    "question_unavailable": {"en": "Closed <now>.", "de": "Geschlossen."},
    "form_update_failed": {"en": "Not now: {reason}", "de": "Nicht jetzt: {reason}"},
    "answer_rejected": {"en": "Try again: {reason}", "de": "Bitte nochmal: {reason}"},
    "no_reason_retry": {"en": "It does not fit.", "de": "Das passt nicht."},
    "field_minimum": {"en": "{min} or more", "de": "Mindestens {min}"},
}
_CLOSED = {
    "built in": "This question is no longer available.",
    "route": "Closed &lt;now&gt;.",
    "language": "Geschlossen.",
}


@pytest.fixture(params=["built in", "route", "language"])
def told(request: pytest.FixtureRequest, stub_conversations) -> str:
    """Whose text is read: a route's that sets none, one's that does, or that one's in the person's language."""
    if request.param != "built in":
        stub_conversations.routes[TEST_WORKSPACE_ID] = _ROUTE_TEXTS
    if request.param == "language":
        stub_conversations.languages[CONVERSATION] = "de"
    return request.param


class _Slack(SlackViews):
    """Slack's side of the calls: the messages ``posted``, and in ``whispers`` the lines shown to one person alone."""

    def __init__(self) -> None:
        super().__init__()
        self.posted: list[dict[str, Any]] = []
        self.whispers: list[dict[str, Any]] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat.postMessage"):
            self.posted.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "ts": "123.456", "channel": CONVERSATION})
        if request.url.path.endswith("/chat.postEphemeral"):
            self.whispers.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        return await super().handler(request)


@pytest.fixture
async def slack(stub_app):
    slack = _Slack()
    async with httpx.AsyncClient(transport=httpx.MockTransport(slack.handler)) as client:
        stub_app.clients.by_class[HttpxClient] = client
        yield slack
        stub_app.clients.by_class.pop(HttpxClient)


async def _act(payload: dict[str, Any]) -> Response:
    """Send ``payload`` through the door and let its work end."""
    response = await slack_interactive(signed_interactive_request({**payload, "team": {"id": TEST_WORKSPACE_ID}}))
    assert response.status_code == 200
    await work(response)
    return response


async def _submit(modal: OpenModal) -> None:
    response = await _act(modal.submit())
    if response.background is None:
        modal.show(body_json(response)["view"])


async def _opened(slack: SlackViews, **parts: Any) -> OpenModal:
    question = make_question({"count": {"type": "integer"}}, **parts)
    await post_question(question)
    modal = await OpenModal.open(slack, question)
    modal.enter("count", "2")
    return modal


def _tap(message: dict[str, Any]) -> dict[str, Any]:
    """A tap on the first button of ``message``."""
    (*_, actions) = message["blocks"]
    button = actions["elements"][0]
    return {
        "type": "block_actions",
        "trigger_id": "trg-1",
        "user": {"id": "U1"},
        "container": {"type": "message", "message_ts": "123.456", "channel_id": CONVERSATION},
        "actions": [{"action_id": button["action_id"], "action_ts": "1700.1", "value": button["value"]}],
    }


# -- a question that is over ----------------------------------------------------


@pytest.mark.parametrize(
    "asked",
    [
        {"answer_format": "form", "schema": {"type": "object", "properties": {"count": {"type": "integer"}}}},
        {"answer_format": "select", "options": ["a", "b"]},
    ],
    ids=["form", "option"],
)
async def test_a_late_tap(slack, told, asked: dict[str, Any]):
    await SlackChannel().deliver(make_delivery(**asked, interaction_id=INTERACTION_ID))
    await release_question(INTERACTION_ID)

    await _act(_tap(slack.posted[0]))

    assert [whisper["text"] for whisper in slack.whispers] == [_CLOSED[told]]


async def test_a_submit_of_a_view_whose_question_is_gone(slack, told):
    modal = await _opened(slack)
    await release_question(INTERACTION_ID)

    await _submit(modal)

    assert modal.texts == [_CLOSED[told]]


async def test_a_change_in_a_view_whose_question_is_gone(slack, told):
    modal = await _opened(slack)
    await release_question(INTERACTION_ID)

    await _act(modal.change("count"))

    assert modal.texts == [_CLOSED[told]]


# -- a form that could not update -------------------------------------------------


@pytest.mark.parametrize("trigger", ["change", "submit"])
async def test_a_form_that_could_not_update(slack, told, interactions, trigger: str):
    modal = await _opened(slack, reactions={"field_changed": ["count"], "submitted": True})
    interactions.react_error = FormReactionError("the handler is away")

    await _act(modal.change("count") if trigger == "change" else modal.submit())

    assert modal.texts[1:] == [
        {
            "built in": "Sorry, this form could not be updated right now. Please try again.",
            "route": "Not now: the handler is away",
            "language": "Nicht jetzt: the handler is away",
        }[told]
    ]


# -- an answer that is refused ----------------------------------------------------


_REFUSED: dict[str, Callable[[str], str]] = {
    "built in": lambda reason: f"Sorry, that didn't match what the question expects. {reason} Please try again.",
    "route": lambda reason: f"Try again: {reason}",
    "language": lambda reason: f"Bitte nochmal: {reason}",
}


async def _refusal(slack: SlackViews, channels: Any, reason: str | None) -> list[str]:
    modal = await _opened(slack)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason, channels.inbound_retry_field = reason, "count"
    await _submit(modal)
    return modal.under("count")


async def test_a_refused_answer(slack, told, channels):
    assert await _refusal(slack, channels, "Pick 3.") == [f":warning: {_REFUSED[told]('Pick 3.')}"]


async def test_a_refused_answer_the_door_gives_no_reason_for(slack, told, channels):
    reason = {
        "built in": "The answer wasn't in the expected format.",
        "route": "It does not fit.",
        "language": "Das passt nicht.",
    }[told]

    assert await _refusal(slack, channels, None) == [f":warning: {_REFUSED[told](reason)}"]


@pytest.mark.parametrize("own", [False, True], ids=["the reply", "the field's own sentence"])
async def test_a_value_the_form_left_broken(slack, told, interactions, own: bool):
    wording = {"form": {"fields": {"count": {"invalid": "Three at least."}}}} if own else None
    modal = await _opened(slack, reactions={"submitted": True}, wording=wording)
    interactions.react_result = {"values": {"count": 1}}
    interactions.shape_judge = lambda _values: [
        FormShapeError(field="count", kind=FormShapeKind.MINIMUM, params={"minimum": 3}, message="unread")
    ]

    await _submit(modal)

    line = {"built in": "Enter a number of at least 3", "route": "3 or more", "language": "Mindestens 3"}[told]
    assert modal.under("count") == [f":warning: {'Three at least.' if own else line}"]
