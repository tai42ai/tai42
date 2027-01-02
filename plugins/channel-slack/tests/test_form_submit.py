"""A form's Submit: the outcome a person reads, at once or over the waiting view, and what is forwarded of it."""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
from collections.abc import AsyncIterator, Mapping
from typing import Any
from unittest.mock import AsyncMock

import pytest
from tai42_contract.channels import AnswerForwardError, InboundAnswerOutcome
from tai42_contract.interactions import (
    FormReactionError,
    FormReactionHandlerError,
    FormReactionRequestError,
    FormShapeError,
    FormShapeKind,
    SubmittedEvent,
)

from tai42_channel_slack.correlation import get_view, release_question
from tai42_channel_slack.inbound.form_acts import field_changed

from .conftest import TEST_WORKSPACE_ID, body_json, make_bot
from .form_modal import (
    CONVERSATION,
    INTERACTION_ID,
    OpenModal,
    SlackViews,
    change,
    held_view,
    make_question,
    post_question,
    press_back,
    press_submit,
    slack_views,
    work,
)

pytestmark = pytest.mark.usefixtures("slack_env", "fake_redis")

_FAILED = "Sorry, this form could not be updated right now. Please try again."
_OVER = "This question is no longer available."
_REQUIRED = "This field is required"
_WAITING = "Sending your answer…"
_SENT = "Your answer was sent."
_CHECK = {"submitted": True}
_LISTING = {**_CHECK, "field_changed": ["name"], "choices": ["plan"]}
_PROPERTIES: dict[str, Any] = {
    "name": {"type": "string"},
    "plan": {"type": "string", "control": "dropdown"},
}
_LISTS = {"plan": [{"value": "a"}, {"value": "b"}]}


@pytest.fixture
async def slack(stub_app) -> AsyncIterator[SlackViews]:
    async with slack_views(stub_app) as views:
        yield views


@pytest.fixture(autouse=True)
def forwarded(channels):
    """The ladder accepts, unless a test says otherwise."""
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    return channels.inbound_calls


async def _opened(slack: SlackViews, properties: dict[str, Any] | None = None, **parts: Any) -> OpenModal:
    parts.setdefault("options", {} if properties else _LISTS)
    question = make_question(properties or _PROPERTIES, **parts)
    await post_question(question)
    return await OpenModal.open(slack, question)


def _pages(*fields: str, **review: Any) -> list[dict[str, Any]]:
    elements = [{"kind": "field", "name": name} for name in fields]
    return [{"title": "One", "elements": elements}, {"title": "Check", "kind": "review", "elements": [], **review}]


def _needs(*names: str):
    """A shape check that asks for ``names``."""

    def judge(values: Mapping[str, Any]) -> list[FormShapeError]:
        return [
            FormShapeError(field=name, kind=FormShapeKind.REQUIRED, params={}, message="unread")
            for name in names
            if name not in values
        ]

    return judge


async def _submitted(modal: OpenModal) -> None:
    """Press Submit and let its work end."""
    await work(await press_submit(modal))


# -- answered at once ---------------------------------------------------------------


async def test_an_accepted_answer_closes_the_view_with_an_empty_200(slack, forwarded, interactions):
    modal = await _opened(slack)
    modal.enter("name", "Alice")
    modal.enter("plan", "b")

    response = await press_submit(modal)

    assert (response.status_code, response.body, response.background) == (200, b"", None)
    assert slack.painted == []
    (call,) = forwarded
    assert (call.correlation_key, call.answer) == (INTERACTION_ID, {"name": "Alice", "plan": "b"})
    assert (interactions.react_calls, interactions.shape_calls) == ([], [])
    assert await get_view(modal.view_id) is None


async def test_an_answer_that_enters_the_conversation_is_addressed_to_the_questions_own(slack, forwarded):
    modal = await _opened(slack)
    modal.enter("name", "Alice")

    await press_submit(modal)

    bridge = forwarded[0].bridge
    assert (bridge.our_identity, bridge.client_address, bridge.cap_key) == (
        TEST_WORKSPACE_ID,
        CONVERSATION,
        CONVERSATION,
    )
    assert bridge.provider_message_id == modal.view_id
    assert "Alice" in bridge.bridge_text
    assert bridge.owns_retry_notice
    # A Submit is no message: nothing can quote it, and it quotes none.
    assert (bridge.medium_message_id, bridge.reply_to_medium_message_id) == (None, None)


async def test_a_moment_is_forwarded_in_the_persons_own_zone(slack, forwarded):
    question = make_question({"at": {"type": "string", "format": "date-time"}}, time_zone="UTC")
    await post_question(question)
    modal = await OpenModal.open(slack, question, time_zone="Asia/Jerusalem")
    modal.enter("at", 1777626000)

    await press_submit(modal)

    assert forwarded[0].answer == {"at": "2026-05-01T12:00:00+03:00"}


async def test_a_field_the_values_show_is_drawn_before_anything_is_sent(slack, forwarded):
    modal = await _opened(
        slack,
        {
            "kind": {"type": "string"},
            "detail": {"type": "string", "visibleWhen": {"field": "kind", "equals": "other"}},
        },
        values={"detail": "prefilled"},
    )
    modal.enter("kind", "other")

    await press_submit(modal)

    assert forwarded == []
    assert (modal.entry("kind"), modal.entry("detail")) == ("other", "prefilled")
    await press_submit(modal)
    assert forwarded[0].answer == {"kind": "other", "detail": "prefilled"}
    assert modal.closed


async def test_a_hidden_fields_value_is_not_sent(slack, forwarded):
    modal = await _opened(
        slack,
        {
            "kind": {"type": "string"},
            "detail": {"type": "string", "visibleWhen": {"field": "kind", "equals": "other"}},
        },
        values={"detail": "prefilled"},
    )
    modal.enter("kind", "main")

    await press_submit(modal)

    assert forwarded[0].answer == {"kind": "main"}


@pytest.mark.parametrize(
    ("reason", "drawn"),
    [("Pick b.", "Pick b."), (None, "The answer wasn't in the expected format.")],
    ids=["the door's reason", "no reason"],
)
async def test_a_refused_answer_draws_its_reason_under_the_field(slack, channels, reason, drawn):
    modal = await _opened(slack)
    modal.enter("name", "Alice")
    modal.enter("plan", "a")
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason, channels.inbound_retry_field = reason, "plan"

    await press_submit(modal)

    line = f"Sorry, that didn't match what the question expects. {drawn} Please try again."
    assert modal.under("plan") == [f":warning: {line}"]
    assert modal.under("name") == []
    assert (modal.entry("name"), modal.entry("plan")) == ("Alice", "a")


async def test_a_refusal_that_names_no_field_of_the_view_stands_under_the_first(slack, channels):
    modal = await _opened(slack)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason, channels.inbound_retry_field = "Fill at least one.", None

    await press_submit(modal)

    assert "Fill at least one." in modal.under("name")[0]


async def test_a_second_submit_is_drawn_without_the_line_already_read(slack, channels):
    modal = await _opened(slack)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason, channels.inbound_retry_field = "Pick b.", "plan"
    await press_submit(modal)
    channels.inbound_retry_reason, channels.inbound_retry_field = "Too short.", "name"

    await press_submit(modal)

    assert modal.under("plan") == []
    assert "Too short." in modal.under("name")[0]


@pytest.mark.parametrize("outcome", [InboundAnswerOutcome.BRIDGED, InboundAnswerOutcome.NO_CORRELATION])
async def test_an_answer_to_a_question_that_ended_draws_so(slack, channels, outcome):
    modal = await _opened(slack)
    channels.inbound_outcome = outcome

    await press_submit(modal)

    assert modal.texts == [_OVER]
    assert not modal.closed


async def test_a_refused_answer_passed_on_as_a_message_closes_the_view(slack, channels):
    modal = await _opened(slack)
    channels.inbound_outcome = InboundAnswerOutcome.BRIDGED_KEPT

    await press_submit(modal)

    assert modal.closed


async def test_a_failed_forward_keeps_the_entries_and_says_so(slack, channels, caplog):
    modal = await _opened(slack)
    modal.enter("name", "Alice")
    channels.inbound_error = AnswerForwardError("the store is away")

    with caplog.at_level(logging.ERROR):
        await press_submit(modal)

    assert any(_FAILED in text for text in modal.texts)
    assert modal.entry("name") == "Alice"
    assert "the answer of form int-77 was not forwarded" in caplog.text
    channels.inbound_error = None
    await press_submit(modal)
    assert modal.closed


async def test_a_submit_on_a_question_that_is_over_draws_so(slack, forwarded):
    modal = await _opened(slack)
    await release_question(INTERACTION_ID)

    await press_submit(modal)

    assert modal.texts == [_OVER]
    assert forwarded == []


async def test_a_pick_its_list_lacks_keeps_the_form_open_and_is_never_passed_on(slack, forwarded, interactions):
    modal = await _opened(slack, required=["plan"], reactions=_LISTING)
    modal.enter("name", "Alice")
    response = await field_changed(make_bot(), modal.change("name"))
    modal.enter("plan", "a")
    interactions.react_result = {"options": {"plan": [{"value": "c"}]}}
    await work(response)
    interactions.react_result = {}
    interactions.shape_judge = _needs("plan")

    await _submitted(modal)

    assert forwarded == []
    assert _REQUIRED in modal.under("plan")[0]
    assert (modal.fields, modal.entry("plan")) == (["name/0", "plan/1"], None)


# -- the review page ----------------------------------------------------------------


async def test_the_review_page_takes_the_fields_place_and_its_submit_sends(slack, forwarded):
    modal = await _opened(slack, pages=_pages("name", "plan"))
    modal.enter("name", "Alice")

    await press_submit(modal)

    assert forwarded == []
    assert modal.fields == []
    assert any("Alice" in text for text in modal.texts)
    assert (await held_view(modal)).stage == "review"

    await press_submit(modal)
    assert forwarded[0].answer == {"name": "Alice"}
    assert modal.closed


async def test_a_submit_after_the_back_button_draws_the_review_again(slack, forwarded):
    modal = await _opened(slack, pages=_pages("name", "plan"))
    modal.enter("name", "Alice")
    await press_submit(modal)
    await press_back(modal)
    modal.enter("name", "Bob")

    await press_submit(modal)

    assert forwarded == []
    assert any("Bob" in text for text in modal.texts)


async def test_a_refusal_at_the_review_draws_the_fields_with_the_reason(slack, channels):
    modal = await _opened(slack, pages=_pages("name", "plan"))
    modal.enter("name", "Alice")
    await press_submit(modal)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason, channels.inbound_retry_field = "Too short.", "name"

    await press_submit(modal)

    assert modal.entry("name") == "Alice"
    assert "Too short." in modal.under("name")[0]
    assert (await held_view(modal)).stage == "fields"


async def test_a_pick_cleared_before_the_review_is_held_to_its_shape_at_the_reviews_submit(
    slack, forwarded, interactions
):
    modal = await _opened(slack, pages=_pages("name", "plan"), reactions=_LISTING)
    modal.enter("name", "Alice")
    response = await field_changed(make_bot(), modal.change("name"))
    modal.enter("plan", "a")
    interactions.react_result = {"options": {"plan": [{"value": "c"}]}}
    await work(response)
    interactions.react_result = {}
    interactions.shape_judge = _needs("plan")
    await _submitted(modal)
    assert modal.fields == []

    await _submitted(modal)

    assert forwarded == []
    assert _REQUIRED in modal.under("plan")[0]


# -- answered with the waiting view ---------------------------------------------------


async def test_a_submit_with_a_check_waits_then_says_the_answer_was_sent(slack, forwarded, interactions):
    modal = await _opened(slack, reactions=_CHECK)
    modal.enter("name", "Alice")

    response = await press_submit(modal)

    assert modal.texts == [_WAITING]
    assert (interactions.react_calls, forwarded) == ([], [])
    assert (await held_view(modal)).stage == "waiting"
    await work(response)
    assert [(call.event, call.partial_values) for call in interactions.react_calls] == [
        (SubmittedEvent(), {"name": "Alice"})
    ]
    assert forwarded[0].answer == {"name": "Alice"}
    assert modal.texts == [_SENT]


async def test_an_answer_the_check_leaves_alone_is_the_doors_to_judge(slack, channels, interactions):
    modal = await _opened(slack, reactions=_CHECK)
    interactions.shape_judge = _needs("name")
    channels.inbound_outcome = InboundAnswerOutcome.BRIDGED_KEPT

    await _submitted(modal)

    assert interactions.shape_calls == []
    assert modal.texts == [_SENT]
    assert (await held_view(modal)).stage == "sent"


async def test_a_refusing_check_leaves_the_form_open_on_its_whole_update(slack, forwarded, interactions):
    modal = await _opened(slack, reactions=_LISTING)
    modal.enter("name", "Alice")
    modal.enter("plan", "a")
    interactions.react_result = {
        "errors": {"plan": "a is taken"},
        "options": {"plan": [{"value": "c"}]},
        "values": {"name": "ALICE"},
    }

    await _submitted(modal)

    assert forwarded == []
    assert (modal.entry("name"), modal.entry("plan")) == ("ALICE", None)
    assert "a is taken" in modal.under("plan")[0]
    modal.enter("plan", "c")
    interactions.react_result = {}
    await _submitted(modal)
    assert forwarded[0].answer == {"name": "ALICE", "plan": "c"}


async def test_a_check_whose_new_list_lacks_a_required_pick_keeps_the_form_open(slack, forwarded, interactions):
    wording = {"form": {"fields": {"plan": {"required": "Choose a plan."}}}}
    modal = await _opened(slack, reactions=_LISTING, wording=wording)
    modal.enter("plan", "a")
    interactions.react_result = {"options": {"plan": [{"value": "c"}]}}
    interactions.shape_judge = _needs("name", "plan")

    await _submitted(modal)

    assert forwarded == []
    assert "Choose a plan." in modal.under("plan")[0]
    assert _REQUIRED in modal.under("name")[0]


async def test_a_value_the_check_sets_is_sent_even_where_slack_cannot_draw_it(slack, forwarded, interactions):
    modal = await _opened(slack, reactions=_CHECK)
    modal.enter("plan", "a")
    interactions.react_result = {"values": {"plan": "z"}}

    await _submitted(modal)

    assert forwarded[0].answer == {"plan": "z"}
    assert modal.texts == [_SENT]


@pytest.mark.parametrize("required", [False, True], ids=["optional", "required"])
async def test_a_hidden_prefill_the_check_shows_is_not_answered(slack, forwarded, interactions, required):
    modal = await _opened(
        slack,
        {
            "kind": {"type": "string"},
            "detail": {"type": "string", "visibleWhen": {"field": "kind", "equals": "other"}},
        },
        values={"detail": "prefilled"},
        reactions=_CHECK,
    )
    modal.enter("kind", "main")
    interactions.react_result = {"values": {"kind": "other"}}
    interactions.shape_judge = _needs("detail") if required else None

    await _submitted(modal)

    assert interactions.react_calls[0].partial_values == {"kind": "main"}
    assert interactions.shape_calls[0].values == {"kind": "other"}
    if required:
        assert forwarded == []
        assert _REQUIRED in modal.under("detail")[0]
        assert modal.entry("detail") == "prefilled"
    else:
        assert forwarded[0].answer == {"kind": "other"}


@pytest.mark.parametrize("raised", [RuntimeError("boom"), FormReactionError("away")], ids=["any failure", "a reason"])
async def test_a_check_that_fails_keeps_the_entries_and_says_so(slack, forwarded, interactions, caplog, raised):
    modal = await _opened(slack, reactions=_CHECK)
    modal.enter("name", "Alice")
    interactions.react_error = raised

    with caplog.at_level(logging.ERROR):
        await _submitted(modal)

    assert forwarded == []
    assert any(_FAILED in text for text in modal.texts)
    assert modal.entry("name") == "Alice"
    assert "the submit check of form int-77 failed" in caplog.text


async def test_the_log_of_a_refused_submit_names_the_form_and_the_kind_and_not_the_value(slack, interactions, caplog):
    modal = await _opened(slack, reactions=_CHECK)
    modal.enter("name", "typed-by-a-person")
    interactions.react_error = FormReactionRequestError("'typed-by-a-person' is not of type 'integer'")
    interactions.react_error.__cause__ = ValueError("typed-by-a-person")

    with caplog.at_level(logging.DEBUG):
        await _submitted(modal)

    assert "the submit check of form int-77 failed: FormReactionRequestError" in caplog.text
    assert "typed-by-a-person" not in caplog.text


async def test_a_failed_read_of_the_line_does_not_carry_the_refused_submit(
    slack, interactions, stub_app, monkeypatch: pytest.MonkeyPatch
):
    modal = await _opened(slack, reactions=_CHECK)
    modal.enter("name", "Alice")
    interactions.react_error = FormReactionRequestError("'typed-by-a-person' is not of type 'integer'")
    monkeypatch.setattr(stub_app.conversations, "reply_texts", AsyncMock(side_effect=RuntimeError("no store")))

    with pytest.raises(RuntimeError, match="no store") as failed:
        await _submitted(modal)

    assert "typed-by-a-person" not in "".join(traceback.format_exception(failed.value))


async def test_a_check_s_handler_failure_is_told_and_left_to_the_platform_s_log(slack, interactions, caplog):
    modal = await _opened(slack, reactions=_CHECK)
    modal.enter("name", "Alice")
    interactions.react_error = FormReactionHandlerError("'typed-by-a-person' is not of type 'integer'")

    await _submitted(modal)

    assert any(_FAILED in text for text in modal.texts)
    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


async def test_a_refusing_check_slack_cannot_draw_leaves_the_record_as_it_was(slack, interactions):
    modal = await _opened(slack, reactions=_CHECK)
    modal.enter("name", "Alice")
    interactions.react_result = {"errors": {"name": "no"}, "values": {"plan": "z"}}

    await _submitted(modal)

    assert any(_FAILED in text for text in modal.texts)
    assert modal.under("name") == []
    assert (await held_view(modal)).values == {"name": "Alice"}


async def test_a_deferred_submit_draws_the_review_page_in_place(slack, forwarded, interactions):
    modal = await _opened(slack, reactions=_CHECK, pages=_pages("name", "plan"))
    modal.enter("name", "Alice")

    await _submitted(modal)

    assert (interactions.react_calls, forwarded) == ([], [])
    assert any("Alice" in text for text in modal.texts)
    await _submitted(modal)
    assert forwarded[0].answer == {"name": "Alice"}
    assert modal.texts == [_SENT]


async def test_a_question_that_ends_while_the_check_runs_draws_so(slack, channels, interactions, monkeypatch):
    modal = await _opened(slack, reactions=_CHECK)
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION

    async def ends(*_args: Any) -> dict[str, Any]:
        await release_question(INTERACTION_ID)
        return {}

    monkeypatch.setattr(interactions, "react", ends)

    await _submitted(modal)

    assert modal.texts == [_OVER]


async def test_a_submit_while_a_reaction_runs_is_judged_on_what_the_reaction_wrote(
    slack, forwarded, interactions, monkeypatch
):
    modal = await _opened(slack, reactions={"field_changed": ["name"]})
    let_go = asyncio.Event()

    async def react(*_args: Any) -> dict[str, Any]:
        await let_go.wait()
        return {"values": {"plan": "b"}}

    monkeypatch.setattr(interactions, "react", react)
    modal.enter("name", "Alice")
    changing = asyncio.create_task(work(await field_changed(make_bot(), modal.change("name"))))
    modal.enter("plan", "a")

    response = await press_submit(modal)
    assert modal.texts == [_WAITING]
    submitting = asyncio.create_task(work(response))
    await asyncio.sleep(0.3)
    assert forwarded == []
    let_go.set()
    await asyncio.gather(changing, submitting)

    # The pick was made in the block the reaction's value replaced.
    assert forwarded[0].answer == {"name": "Alice", "plan": "b"}
    assert interactions.shape_calls != []
    assert modal.texts == [_SENT]


async def test_the_answer_to_slack_is_an_update_of_the_view(slack, channels):
    modal = await _opened(slack)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT

    response = await press_submit(modal)

    body = body_json(response)
    assert set(body) == {"response_action", "view"}
    assert "hash" not in json.dumps(body)


async def test_a_change_after_a_refusal_redraws_without_it(slack, channels):
    modal = await _opened(slack)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason, channels.inbound_retry_field = "Pick b.", "plan"
    await press_submit(modal)

    await change(modal, "name", "Alice")

    assert modal.under("plan") == []
