"""A question asked on Slack while people act on it: a form's every act acknowledged at once, its work painted on the
open modal after.

* each person holds a form of their own, and one that outlives its question says so;
* a change shows and hides the fields its value decides, every other entry standing; a value the form writes
  is drawn in a new block, and an entry still made in the old one is left out;
* Submit is answered with what comes next: a field not shown yet, the review page, the fields with a refused
  one's line, or the closed form; with a check to run first it is answered with a waiting view, and the check's
  outcome is painted over it; a check that raises, and an answer that does not fit, bring the fields back;
* a form's own logic writes values, choice lists and lines while the person goes on: what they type meanwhile
  stands, and what Slack cannot draw is left out whole;
* an answer passed on goes to the conversation Slack put the question in;
* a question answered or cancelled outside Slack leaves nothing kept for it, its waiting caller has the answer or
  is told of the withdrawal, and whoever acts on it in Slack after that is told so, once.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Any

import pytest
import redis as redis_lib

from tai42_e2e.asks import ask_over, told_withdrawn, withdrawn_ask_over
from tai42_e2e.channel_doors import SLACK_INBOUND_PATH, post_inbound
from tai42_e2e.channel_recordings import recording_route
from tai42_e2e.channel_stubs import SLACK_TEAM, FakeSlack, VendorAnswer
from tai42_e2e.connections import connected_account
from tai42_e2e.keys import mint_admin_key
from tai42_e2e.manifests import SLACK_ALLOWED_RECIPIENTS, SLACK_DEFAULT_RECIPIENT, channel_account_fields
from tai42_e2e.pending_asks import find_pending, is_pending
from tai42_e2e.probe_records import decoded_records, first_record, wait_decoded_records
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.route_reply_texts import QUESTION_UNAVAILABLE_TEXT, answer_rejected_text
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.form_reaction_script import SCRIPTED_FORM_REACTION

from ._slack_support import (
    SLACK_NEEDS,
    SlackModal,
    answer_reactions,
    asked,
    asked_id,
    landed,
    landing_in,
    open_button,
    signing_secret,
    tap,
    wait_ephemeral,
    worded_slack_route,
)
from ._support import await_true

pytestmark = [
    pytest.mark.leg("mock", "slack"),
    pytest.mark.needs(*SLACK_NEEDS, "kind:identity", "probe-tools", "store:redis", "setting:seeded-access-control"),
    pytest.mark.usefixtures("media_bridge_default_accounts"),
]

# ``detail`` stands on the form only for a long ``kind``.
_CONDITIONAL = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["short", "long"]},
        "label": {"type": "string"},
        "detail": {"type": "string", "visibleWhen": {"field": "kind", "equals": "long"}},
    },
    "required": ["kind", "label"],
}

# What the ``e2e_form_reaction`` probe answers a change of ``tier`` with: a gold pick writes ``label``, a plain
# one clears it, a silver one raises, and a bronze one is refused on the field, at the submit check too.
_REACTING = {
    "type": "object",
    "properties": {
        "label": {"type": "string"},
        "tier": {"type": "string", "enum": ["gold", "silver", "bronze", "plain"]},
    },
    "required": ["label", "tier"],
}
_TIER_REFUSED = "The e2e reaction refuses this tier"

# A form whose ``tier`` the scripted reaction reads: ``note`` stands on it only for a silver one.
_PICKING = {
    "type": "object",
    "properties": {
        "label": {"type": "string"},
        "tier": {"type": "string", "enum": ["gold", "silver", "bronze"]},
        "tags": {"type": "array", "items": {"type": "string", "enum": ["a", "b", "c"]}},
        "note": {"type": "string", "visibleWhen": {"field": "tier", "equals": "silver"}},
        "remark": {"type": "string"},
    },
}

# ``label`` takes no exclamation mark, which Slack does not check as the person types.
_SHAPED = {
    "type": "object",
    "properties": {
        "label": {"type": "string", "pattern": "^[^!]*$"},
        "tier": {"type": "string", "enum": ["gold", "silver"]},
    },
    "required": ["label", "tier"],
}
_MISSHAPEN = "This value is not in the expected form"

# How the caller asks a question that ends at each door.
_CALL_ENDED_AT = {"answer": ask_over, "cancel": withdrawn_ask_over}

_SENDING = "Sending your answer…"
_SENT = "Your answer was sent."
_UPDATE_FAILED = "Sorry, this form could not be updated right now. Please try again."


def _asked_form(
    bridge: tuple[TaiStack, str], slack: FakeSlack, question: str, **form: Any
) -> AbstractAsyncContextManager[tuple[asyncio.Task[object], dict[str, Any]]]:
    """The form asked on slack while the block runs: the task that resolves with its answer, and its post."""
    stack, root_token = bridge
    return asked(stack, slack, question, auth=root_token, answer_format="form", **form)


async def _reacting(
    stack: TaiStack,
    slack: FakeSlack,
    uniq: Callable[[str], str],
    reactions: dict[str, Any],
    wording: dict[str, Any] | None = None,
    *,
    schema: dict[str, Any] = _REACTING,
    lands_in: str | None = None,
    **form: Any,
) -> tuple[str, SlackModal]:
    """Ask the reacting form under a key of its own and open it: the question's id, and the open form. Slack puts the
    question in the conversation ``lands_in`` where one is given."""
    question = uniq("slack_reacting_q")
    _key_id, key = await mint_admin_key(stack.api(port=stack.port_a), uniq)
    landing = nullcontext() if lands_in is None else landing_in(slack, lands_in)
    async with stack.mcp(port=stack.port_a, auth=key) as mcp:
        with landing:
            await mcp.call_tool(
                "e2e_reacting_form_ask",
                {
                    "question": question,
                    "channel": "slack",
                    "recipient": SLACK_ALLOWED_RECIPIENTS[0],
                    "schema": schema,
                    "reactions": reactions,
                    "expiry_seconds": 120.0,
                    "wording": wording,
                    **form,
                },
            )
    post = await (wait_one_send(slack, question) if lands_in is None else landed(slack, question, lands_in))
    return asked_id(post), await SlackModal.open(stack, slack, post)


async def _scripted(
    stack: TaiStack, slack: FakeSlack, uniq: Callable[[str], str], reactions: dict[str, Any], **form: Any
) -> tuple[str, SlackModal]:
    """The reacting form whose reactions take the answers the test leaves for them, asked and open."""
    return await _reacting(stack, slack, uniq, reactions, reaction_tool=SCRIPTED_FORM_REACTION, **form)


def _reactions(stack: TaiStack, interaction_id: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Every event the form's reaction was called with so far, beside the values it was given."""
    return [(record["event"], record["values"]) for record in decoded_records(stack, f"form_reaction:{interaction_id}")]


async def _resumed_with(stack: TaiStack, interaction_id: str) -> Any:
    """The answer the asking run went on with."""
    resumed = await first_record(
        stack, f"async_resume:{interaction_id}", deadline=30.0, message="the submitted form never resumed its ask"
    )
    return json.loads(resumed["value"])


def _unanswered(stack: TaiStack, interaction_id: str) -> bool:
    return decoded_records(stack, f"async_resume:{interaction_id}") == []


def _conversation() -> str:
    return f"D0{uuid.uuid4().hex[:10].upper()}"


async def test_each_person_fills_a_form_of_their_own_and_one_answer_ends_them_all(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    closed = {"question_unavailable": {"en": "Answered by R&D."}}
    async with (
        worded_slack_route(stack, uniq, closed),
        _asked_form(media_bridge_stack, fake_slack, uniq("slack_people_q"), schema=_CONDITIONAL) as (task, post),
    ):
        alice = await SlackModal.open(stack, fake_slack, post, user="U0ALICE")
        bob = await SlackModal.open(stack, fake_slack, post, user="U0BOB")
        await alice.change("kind", "long")
        await alice.painted()
        assert alice.fields == ["kind/0", "label/0", "detail/0"]

        # Bob's own form took nothing of Alice's: his pick alone decides what he is shown.
        await bob.change("kind", "short")
        await bob.painted()
        assert bob.fields == ["kind/0", "label/0"]
        assert bob.entry("kind") == "short"

        answer = {"kind": "long", "label": uniq("slack_people_label"), "detail": "all of it"}
        alice.enter("label", answer["label"])
        alice.enter("detail", answer["detail"])
        await alice.submit()
        assert alice.closed
        assert await asyncio.wait_for(task, timeout=15.0) == answer

        # The question is over: a form still open says so at its next act, and the button to whoever taps it.
        await bob.change("kind", "long")
        await bob.painted()
        assert bob.drawn == ["Answered by R&amp;D."]
        assert "submit" not in bob.view
        assert await tap(stack, fake_slack, post, open_button(post), user="U0CAROL") == {"status": "unavailable"}
        told = await wait_ephemeral(fake_slack, channel=SLACK_DEFAULT_RECIPIENT, user="U0CAROL")
        assert told["text"] == "Answered by R&amp;D."


async def test_a_form_opens_filled_and_with_the_choices_the_ask_sent(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    label = uniq("slack_filled_label")
    schema = {
        "type": "object",
        "properties": {
            **_CONDITIONAL["properties"],
            "remark": {"type": "string", "visibleWhen": {"field": "kind", "equals": "short"}},
        },
    }
    data = {
        "values": {"kind": "long", "label": label, "detail": "all of it", "remark": "in a word"},
        "options": {
            "kind": [{"value": "short"}, {"value": "long", "label": "In full", "description": "Every part of it"}]
        },
    }
    async with _asked_form(media_bridge_stack, fake_slack, uniq("slack_filled_q"), schema=schema, data=data) as (
        task,
        post,
    ):
        modal = await SlackModal.open(stack, fake_slack, post)
        # The filled ``kind`` already shows the field that depends on it.
        assert modal.fields == ["kind/0", "label/0", "detail/0"]
        assert [modal.entry(name) for name in ("kind", "label", "detail")] == ["long", label, "all of it"]
        assert modal.element("kind")["options"] == [
            {"text": {"type": "plain_text", "text": "short"}, "value": "short"},
            {
                "text": {"type": "plain_text", "text": "In full"},
                "value": "long",
                "description": {"type": "plain_text", "text": "Every part of it"},
            },
        ]

        # A field shown for the first time shows what the ask filled it with.
        await modal.change("kind", "short")
        await modal.painted()
        assert modal.fields == ["kind/0", "label/0", "remark/0"]
        assert modal.entry("remark") == "in a word"
        await modal.submit()
        assert modal.closed
        sent = {"kind": "short", "label": label, "remark": "in a word"}
        assert await asyncio.wait_for(task, timeout=15.0) == sent


async def test_a_change_shows_and_hides_a_field_and_every_other_entry_stands(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    label = uniq("slack_shown_label")
    async with _asked_form(media_bridge_stack, fake_slack, uniq("slack_shown_q"), schema=_CONDITIONAL) as (task, post):
        modal = await SlackModal.open(stack, fake_slack, post)
        assert modal.fields == ["kind/0", "label/0"]
        assert "dispatch_action" not in modal.block("label")

        modal.enter("label", label)
        await modal.change("kind", "long")
        await modal.painted()
        assert modal.fields == ["kind/0", "label/0", "detail/0"]
        assert (modal.entry("kind"), modal.entry("label")) == ("long", label)

        # What was typed in a field hidden again is no part of the answer.
        modal.enter("detail", "left behind")
        await modal.change("kind", "short")
        await modal.painted()
        assert modal.fields == ["kind/0", "label/0"]
        await modal.submit()
        assert modal.closed
        assert await asyncio.wait_for(task, timeout=15.0) == {"kind": "short", "label": label}


async def test_a_field_the_submitted_entries_show_is_shown_before_the_answer_counts(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, root_token = media_bridge_stack
    question = uniq("slack_unshown_q")
    schema = {
        "type": "object",
        "properties": {
            "code": {"type": "string"},
            "reason": {"type": "string", "visibleWhen": {"field": "code", "equals": "other"}},
        },
        "required": ["code"],
    }
    async with _asked_form(media_bridge_stack, fake_slack, question, schema=schema) as (task, post):
        modal = await SlackModal.open(stack, fake_slack, post)
        # Slack tells of a typed text only once Enter is pressed, so Submit may be the first to tell of it.
        assert modal.block("code")["dispatch_action"] is True
        assert modal.element("code")["dispatch_action_config"] == {"trigger_actions_on": ["on_enter_pressed"]}
        modal.enter("code", "other")
        await modal.submit()
        assert modal.fields == ["code/0", "reason/0"]
        assert modal.entry("code") == "other"
        assert await is_pending(stack, stack.port_b, root_token, question)

        modal.enter("reason", "because")
        await modal.submit()
        assert modal.closed
        assert await asyncio.wait_for(task, timeout=15.0) == {"code": "other", "reason": "because"}


async def test_enter_in_a_typed_field_tells_the_form_of_its_change(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    schema = {
        "type": "object",
        "properties": {
            "a/b": {"type": "string"},
            "reason": {"type": "string", "visibleWhen": {"field": "a/b", "equals": "other"}},
            "amount": {"type": "integer"},
            "size": {"type": "string", "visibleWhen": {"field": "amount", "notEmpty": True}},
            "contact": {"type": "string", "inputMode": "email"},
            "place": {"type": "string", "visibleWhen": {"field": "contact", "notEmpty": True}},
            "link": {"type": "string", "inputMode": "url"},
        },
    }
    interaction_id, modal = await _reacting(stack, fake_slack, uniq, {"field_changed": ["link"]}, schema=schema)
    drawn_as = {
        "a/b": "plain_text_input",
        "amount": "number_input",
        "contact": "email_text_input",
        "link": "url_text_input",
    }
    assert modal.fields == [f"{name}/0" for name in drawn_as]
    for name, control in drawn_as.items():
        assert modal.element(name)["type"] == control
        assert modal.block(name)["dispatch_action"] is True
        assert modal.element(name)["dispatch_action_config"] == {"trigger_actions_on": ["on_enter_pressed"]}

    # Enter shows the field the text calls for with no Submit between; the name's own slash is no write count.
    await modal.change("a/b", "other")
    await modal.painted()
    assert modal.fields == ["a/b/0", "reason/0", "amount/0", "contact/0", "link/0"]
    modal.enter("reason", "because")
    await modal.submit()
    assert modal.closed
    assert await _resumed_with(stack, interaction_id) == {"a/b": "other", "reason": "because"}


async def test_a_refusal_that_names_no_field_stands_under_the_first(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    schema = {
        "type": "object",
        "properties": {"label": {"type": "string"}, "code": {"type": "string"}},
        "minProperties": 1,
    }
    async with _asked_form(media_bridge_stack, fake_slack, uniq("slack_whole_q"), schema=schema) as (task, post):
        modal = await SlackModal.open(stack, fake_slack, post)
        await modal.submit()
        assert modal.fields == ["label/0", "code/0"]
        refused, _, _ = answer_rejected_text("answer does not match schema").partition(" Please")
        assert (modal.under("label") or "").startswith(f":warning: {refused}")

        modal.enter("code", "007")
        await modal.submit()
        assert modal.closed
        assert await asyncio.wait_for(task, timeout=15.0) == {"code": "007"}


async def test_the_review_page_reads_the_answer_back_and_leads_back_to_the_fields(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, root_token = media_bridge_stack
    question = uniq("slack_reviewed_q")
    form = {
        "schema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "title": "Label"},
                "amount": {"type": "integer", "title": "Amount"},
            },
            "required": ["label", "amount"],
        },
        "pages": [
            {"title": "Fill", "elements": [{"kind": "field", "name": name} for name in ("label", "amount")]},
            {
                "title": "Check",
                "kind": "review",
                "elements": [{"kind": "body", "text": "Is this right?"}],
                "button_label": "Send it",
            },
        ],
        "wording": {"form": {"back": "Edit"}},
    }
    async with _asked_form(media_bridge_stack, fake_slack, question, **form) as (task, post):
        modal = await SlackModal.open(stack, fake_slack, post)
        modal.enter("label", "R&D")
        modal.enter("amount", "ten")
        await modal.submit()
        assert modal.drawn == ["Check", "Is this right?", "*Label*: R&amp;D\n*Amount*: ten", "Edit"]
        assert modal.view["submit"]["text"] == "Send it"

        await modal.back()
        await modal.painted()
        assert modal.fields == ["label/0", "amount/0"]
        assert (modal.entry("label"), modal.entry("amount")) == ("R&D", "ten")

        # An answer refused from the review page brings the fields back, the refused one named.
        await modal.submit()
        await modal.submit()
        assert modal.under("amount") == f":warning: {answer_rejected_text('Enter a whole number')}"
        assert await is_pending(stack, stack.port_b, root_token, question)

        modal.enter("amount", "10")
        await modal.submit()
        assert modal.drawn[2] == "*Label*: R&amp;D\n*Amount*: 10"
        await modal.submit()
        assert modal.closed
        assert await asyncio.wait_for(task, timeout=15.0) == {"label": "R&D", "amount": 10}


def _paged(*fields: str) -> list[dict[str, Any]]:
    """One page of ``fields``, then a review page."""
    return [
        {"title": "Fill", "elements": [{"kind": "field", "name": name} for name in fields]},
        {"title": "Check", "kind": "review", "elements": []},
    ]


async def test_the_review_page_reads_what_is_shown_by_its_names_however_long(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    schema = {
        "type": "object",
        "properties": {
            "kind": {
                "type": "string",
                "title": "Kind",
                "oneOf": [{"const": "short", "title": "In brief"}, {"const": "long", "title": "In full"}],
            },
            "detail": {"type": "string", "title": "Detail", "visibleWhen": {"field": "kind", "equals": "long"}},
            "at": {"type": "string", "title": "At", "format": "date-time"},
            "first": {"type": "string", "title": "First"},
            "second": {"type": "string", "title": "Second"},
        },
    }
    form = {"schema": schema, "pages": _paged("kind", "detail", "at", "first", "second")}
    async with _asked_form(media_bridge_stack, fake_slack, uniq("slack_read_back_q"), **form) as (task, post):
        modal = await SlackModal.open(stack, fake_slack, post)
        await modal.submit()
        assert modal.drawn == ["Check", "No answers to review yet.", "Back"]
        await modal.back()
        await modal.painted()

        await modal.change("kind", "long")
        await modal.painted()
        modal.enter("detail", "left behind")
        await modal.change("kind", "short")
        await modal.painted()
        # Together more than the 3000 characters one section of Slack's holds.
        answer = {"kind": "short", "at": "2026-01-01T00:00:00+00:00", "first": "a" * 2000, "second": "b" * 2000}
        modal.enter("at", 1767225600)
        modal.enter("first", answer["first"])
        modal.enter("second", answer["second"])
        await modal.submit()
        title, *read_back, back = modal.drawn
        assert (title, back) == ("Check", "Back")
        # A moment is read back in each reader's own zone, its fallback in UTC where the person's account names none.
        at = "<!date^1767225600^{date_short} {time}|2026-01-01 00:00 UTC>"
        assert read_back == [
            f"*Kind*: In brief\n*At*: {at}\n*First*: {answer['first']}",
            f"*Second*: {answer['second']}",
        ]

        await modal.submit()
        assert modal.closed
        assert await asyncio.wait_for(task, timeout=15.0) == answer


async def test_a_moment_is_entered_in_the_persons_own_time_zone(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    token = channel_account_fields("slack")["bot_token"]
    fake_slack.calls.answers["users.info", token] = VendorAnswer(
        {"ok": True, "user": {"id": "U0ALICE", "tz": "Asia/Tokyo"}}
    )
    schema = {"type": "object", "properties": {"at": {"type": "string", "format": "date-time"}}, "required": ["at"]}
    async with _asked_form(media_bridge_stack, fake_slack, uniq("slack_moment_q"), schema=schema) as (task, post):
        modal = await SlackModal.open(stack, fake_slack, post, user="U0ALICE")
        assert [call.payload for call in fake_slack.calls.named("users.info", token)] == [{"user": "U0ALICE"}]
        # Slack gives a picked moment as its Unix seconds: 2026-01-01T00:00Z.
        modal.enter("at", 1767225600)
        await modal.submit()
        assert modal.closed
        assert await asyncio.wait_for(task, timeout=15.0) == {"at": "2026-01-01T09:00:00+09:00"}


async def test_a_value_the_form_writes_stands_over_an_entry_made_in_the_block_it_replaced(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    async with worded_slack_route(stack, uniq, {"form_update_failed": {"en": "No update. {reason}"}}):
        interaction_id, modal = await _reacting(stack, fake_slack, uniq, {"field_changed": ["tier"]})
        modal.enter("label", "typed")
        # Both picks are made on the screen as it opened, so the second still carries what was typed in the first
        # block of ``label``; the form's own value is written between them.
        await modal.change("tier", "gold")
        await modal.change("tier", "silver")
        await modal.painted()

    assert modal.fields == ["label/1", "tier/0"]
    assert (modal.entry("label"), modal.entry("tier")) == ("picked gold", "silver")
    # The second pick's reaction raised: the route's text stands right under the question.
    banner = {"type": "mrkdwn", "text": "No update.", "verbatim": True}
    assert modal.view["blocks"][1] == {"type": "section", "text": banner}
    assert _reactions(stack, interaction_id) == [
        ({"kind": "field_changed", "field": "tier"}, {"label": "typed", "tier": "gold"}),
        ({"kind": "field_changed", "field": "tier"}, {"label": "picked gold", "tier": "silver"}),
    ]


async def test_a_reaction_writes_a_field_and_clears_it_again(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    _interaction_id, modal = await _reacting(stack, fake_slack, uniq, {"field_changed": ["tier"]})
    modal.enter("label", "typed")
    await modal.change("tier", "gold")
    await modal.painted()
    assert modal.element("label")["initial_value"] == "picked gold"

    await modal.change("tier", "plain")
    await modal.painted()
    assert "initial_value" not in modal.element("label")
    assert modal.entry("label") is None
    assert modal.element("tier")["initial_option"]["value"] == "plain"


async def test_what_a_person_types_while_a_reaction_runs_stands(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    interaction_id, modal = await _scripted(stack, fake_slack, uniq, {"field_changed": ["tier"]})
    modal.enter("label", "first")
    await modal.change("tier", "gold")
    # The pick was acknowledged while its reaction still runs, and nothing is painted yet.
    await wait_decoded_records(stack, f"form_reaction:{interaction_id}")
    assert fake_slack.view_updates == []
    modal.enter("label", "second")
    answer_reactions(stack, interaction_id, {})
    await modal.painted()
    assert modal.fields == ["label/0", "tier/0"]

    await modal.submit()
    assert modal.closed
    assert await _resumed_with(stack, interaction_id) == {"label": "second", "tier": "gold"}


async def test_a_submit_made_while_a_reaction_runs_waits_and_sends_what_the_reaction_left(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    interaction_id, modal = await _scripted(
        stack,
        fake_slack,
        uniq,
        {"field_changed": ["tier"]},
        schema=_PICKING,
        wording={"form": {"title": "Details", "cancel": "Leave"}},
    )
    modal.enter("label", "typed")
    await modal.change("tier", "gold")
    await wait_decoded_records(stack, f"form_reaction:{interaction_id}")
    modal.enter("tags", ["a", "b"])
    await modal.submit()
    assert modal.drawn == [_SENDING]
    assert (modal.view["title"]["text"], modal.view["close"]["text"]) == ("Details", "Leave")
    assert "submit" not in modal.view

    # The reaction writes over the text and takes one of the picks off its list, both made on the submitted screen.
    answer_reactions(
        stack,
        interaction_id,
        {"values": {"label": "written"}, "options": {"tags": [{"value": "b"}, {"value": "c"}]}},
    )
    # What the pick itself paints is the waiting view too: the fields never come back over a Submit.
    assert await modal.painted() == [[_SENDING], [_SENT]]
    assert await _resumed_with(stack, interaction_id) == {"label": "written", "tier": "gold", "tags": ["b"]}


async def test_a_list_the_form_sends_keeps_the_picks_it_offers(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    reactions = {"field_changed": ["tier"], "choices": ["tier"], "submitted": True}
    interaction_id, modal = await _scripted(stack, fake_slack, uniq, reactions, schema=_PICKING)
    gold, silver, plain = ({"value": value} for value in ("gold", "silver", "plain"))
    answer_reactions(
        stack,
        interaction_id,
        {
            "options": {"tier": [gold, silver], "tags": [{"value": "b"}, {"value": "c"}]},
            "values": {"label": "written"},
        },
        {"options": {"tier": [gold, plain]}},
        {"options": {"tier": [plain]}, "values": {"tier": "plain"}},
        {"values": {"label": "written", "remark": None}},
    )

    # The one pick is offered still; of the several, those offered stay.
    modal.enter("tags", ["a", "b"])
    await modal.change("tier", "gold")
    await modal.painted()
    assert modal.fields == ["label/1", "tier/0", "tags/1", "remark/0"]
    assert [modal.entry(name) for name in ("label", "tier", "tags")] == ["written", "gold", ["b"]]
    assert [option["value"] for option in modal.element("tags")["options"]] == ["b", "c"]

    # A list without the pick draws the field anew, empty.
    await modal.change("tier", "silver")
    await modal.painted()
    assert modal.fields == ["label/1", "tier/1", "tags/1", "remark/0"]
    assert modal.entry("tier") is None
    assert [option["value"] for option in modal.element("tier")["options"]] == ["gold", "plain"]

    # A list and the value it is picked from come in one update.
    await modal.change("tier", "gold")
    await modal.painted()
    assert modal.fields == ["label/1", "tier/2", "tags/1", "remark/0"]
    assert modal.entry("tier") == "plain"

    # The value a field holds already, and nothing for an empty one, draw no field anew.
    await modal.change("tier", "plain")
    await modal.painted()
    assert modal.fields == ["label/1", "tier/2", "tags/1", "remark/0"]


async def test_a_line_under_a_field_stands_until_the_next_act_or_another_value(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    interaction_id, modal = await _scripted(stack, fake_slack, uniq, {"field_changed": ["tier"]}, schema=_PICKING)
    refused, line = {"errors": {"tier": "Not this one"}}, ":warning: Not this one"
    answer_reactions(stack, interaction_id, refused, {})
    await modal.change("tier", "gold")
    await modal.painted()
    assert modal.under("tier") == line
    await modal.change("tier", "gold")
    await modal.painted()
    assert modal.under("tier") is None

    # Both picks are made before the first one's line is painted, so only the value of the second takes it away.
    await modal.change("tier", "bronze")
    await modal.change("tier", "silver")
    answer_reactions(stack, interaction_id, refused, {})
    first, second = await modal.painted()
    assert line in first
    assert line not in second


async def test_an_update_that_cannot_be_drawn_or_painted_is_left_out_whole(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    interaction_id, modal = await _scripted(stack, fake_slack, uniq, {"field_changed": ["tier"]}, schema=_PICKING)
    # The first update picks what its field's list does not offer.
    answer_reactions(
        stack,
        interaction_id,
        {"values": {"label": "written", "tier": "nowhere"}},
        {"values": {"label": "written"}},
        {},
    )
    modal.enter("label", "typed")
    await modal.change("tier", "gold")
    await modal.painted()
    assert modal.drawn[1:] == [_UPDATE_FAILED, "label/0", "tier/0", "tags/0", "remark/0"]
    assert (modal.entry("label"), modal.entry("tier")) == ("typed", "gold")

    update = ("views.update", channel_account_fields("slack")["bot_token"])
    fake_slack.calls.answers[update] = VendorAnswer({"ok": False, "error": "internal_error"})
    await modal.change("tier", "bronze")
    await modal.settled()
    assert len(fake_slack.calls.named(*update)) == 2
    del fake_slack.calls.answers[update]

    await modal.change("tier", "silver")
    await modal.painted()
    assert modal.drawn[1:] == ["label/0", "tier/0", "tags/0", "note/0", "remark/0"]
    assert [values for _event, values in _reactions(stack, interaction_id)] == [
        {"label": "typed", "tier": tier} for tier in ("gold", "bronze", "silver")
    ]


async def test_a_submit_with_a_check_waits_and_is_painted_with_its_outcome(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    interaction_id, modal = await _reacting(
        stack, fake_slack, uniq, {"submitted": True}, {"status": {"sending": "One moment…"}}
    )
    label = uniq("slack_checked_label")
    modal.enter("label", label)
    modal.enter("tier", "bronze")
    await modal.submit()
    assert modal.drawn == ["One moment…"]
    assert "submit" not in modal.view

    await modal.painted()
    assert modal.under("tier") == f":warning: {_TIER_REFUSED}"
    assert (modal.entry("label"), modal.entry("tier")) == (label, "bronze")
    assert _unanswered(stack, interaction_id)

    modal.enter("tier", "gold")
    await modal.submit()
    assert modal.drawn == ["One moment…"]
    await modal.painted()
    assert modal.drawn == [_SENT]
    assert await _resumed_with(stack, interaction_id) == {"label": label, "tier": "gold"}


async def test_a_checked_submit_shows_a_field_and_the_review_page_before_the_check_runs(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    schema = {
        "type": "object",
        "properties": {
            "code": {"type": "string"},
            "reason": {"type": "string", "visibleWhen": {"field": "code", "equals": "other"}},
        },
        "required": ["code"],
    }
    interaction_id, modal = await _reacting(
        stack, fake_slack, uniq, {"submitted": True}, schema=schema, pages=_paged("code", "reason")
    )
    modal.enter("code", "other")
    await modal.submit()
    assert modal.drawn == [_SENDING]
    await modal.painted()
    assert modal.fields == ["code/0", "reason/0"]

    modal.enter("reason", "because")
    await modal.submit()
    assert modal.drawn == [_SENDING]
    await modal.painted()
    assert modal.drawn == ["Check", "*code*: other\n*reason*: because", "Back"]
    assert _reactions(stack, interaction_id) == []

    await modal.submit()
    await modal.painted()
    assert modal.drawn == [_SENT]
    assert await _resumed_with(stack, interaction_id) == {"code": "other", "reason": "because"}


async def test_a_check_writes_the_form_it_refuses_and_the_answer_it_passes(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    names = ("label", "tier", "tags", "note", "remark")
    page = [*({"kind": "field", "name": name} for name in names), {"kind": "body", "slot": "total"}]
    interaction_id, modal = await _scripted(
        stack,
        fake_slack,
        uniq,
        {"field_changed": ["tier"], "submitted": True},
        schema=_PICKING,
        pages=[{"title": "Fill", "elements": page}],
    )
    answer_reactions(stack, interaction_id, {"display": {"total": "Two & more left"}}, {})
    await modal.change("tier", "silver")
    await modal.painted()
    assert modal.drawn[1:] == ["Fill", "label/0", "tier/0", "tags/0", "note/0", "remark/0", "Two &amp; more left"]
    modal.enter("note", "left behind")
    await modal.change("tier", "bronze")
    await modal.painted()
    assert modal.drawn[1:] == ["Fill", "label/0", "tier/0", "tags/0", "remark/0", "Two &amp; more left"]

    answer_reactions(
        stack,
        interaction_id,
        {
            "errors": {"tier": "Not this one"},
            "options": {"tier": [{"value": "gold"}, {"value": "bronze"}]},
            "values": {"label": "written"},
            "display": {"total": "One left"},
        },
    )
    await modal.submit()
    await modal.painted()
    refused = ["Fill", "label/1", "tier/0", ":warning: Not this one", "tags/0", "remark/0", "One left"]
    assert modal.drawn[1:] == refused
    assert (modal.entry("label"), modal.entry("tier")) == ("written", "bronze")
    assert [option["value"] for option in modal.element("tier")["options"]] == ["gold", "bronze"]
    assert _unanswered(stack, interaction_id)

    # The check runs on the form, then again at the answer door, on what the first run wrote.
    answer_reactions(stack, interaction_id, {"values": {"label": "final"}}, {})
    modal.enter("tier", "gold")
    await modal.submit()
    await modal.painted()
    assert modal.drawn == [_SENT]
    assert await _resumed_with(stack, interaction_id) == {"label": "final", "tier": "gold"}

    # What was typed in the field hidden again reached none of them.
    changed, submitted = {"kind": "field_changed", "field": "tier"}, {"kind": "submitted"}
    assert _reactions(stack, interaction_id) == [
        (changed, {"tier": "silver"}),
        (changed, {"tier": "bronze"}),
        (submitted, {"tier": "bronze"}),
        (submitted, {"label": "written", "tier": "gold"}),
        (submitted, {"label": "final", "tier": "gold"}),
    ]


async def test_an_answer_the_door_refuses_after_its_check_passed_brings_the_fields_back(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    interaction_id, modal = await _reacting(stack, fake_slack, uniq, {"submitted": True}, schema=_SHAPED)
    modal.enter("label", "now!")
    modal.enter("tier", "gold")
    await modal.submit()
    await modal.painted()
    assert modal.under("label") == f":warning: {answer_rejected_text(_MISSHAPEN)}"
    assert (modal.entry("label"), modal.entry("tier")) == ("now!", "gold")
    assert len(_reactions(stack, interaction_id)) == 1
    assert _unanswered(stack, interaction_id)


# The check runs on the form first, then again at the answer door.
@pytest.mark.parametrize("passed", [pytest.param(0, id="on-the-form"), pytest.param(1, id="at-the-door")])
async def test_a_check_that_raises_brings_the_fields_back_and_sends_nothing(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str], passed: int
) -> None:
    stack, _root = media_bridge_stack
    interaction_id, modal = await _scripted(stack, fake_slack, uniq, {"submitted": True})
    answer_reactions(stack, interaction_id, *[{}] * passed, None)
    answer = {"label": "typed", "tier": "gold"}
    for name, value in answer.items():
        modal.enter(name, value)
    await modal.submit()
    await modal.painted()
    assert modal.drawn[1:] == [_UPDATE_FAILED, "label/0", "tier/0"]
    assert {name: modal.entry(name) for name in answer} == answer
    assert len(_reactions(stack, interaction_id)) == passed + 1
    assert _unanswered(stack, interaction_id)

    answer_reactions(stack, interaction_id, {}, {})
    await modal.submit()
    await modal.painted()
    assert modal.drawn == [_SENT]
    assert await _resumed_with(stack, interaction_id) == answer


@pytest.mark.parametrize("checked", [pytest.param(False, id="a-change"), pytest.param(True, id="the-check")])
async def test_an_answer_the_form_wrote_is_refused_field_by_field_and_goes_nowhere(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str], checked: bool
) -> None:
    stack, _root = media_bridge_stack
    reactions = {"submitted": True} if checked else {"field_changed": ["tier"]}
    schema = {**_SHAPED, "properties": {**_SHAPED["properties"], "code": _SHAPED["properties"]["label"]}}
    interaction_id, modal = await _scripted(stack, fake_slack, uniq, reactions, schema=schema, on_mismatch="bridge")
    written = {"values": {"label": "now!", "code": "no!"}}
    answer_reactions(stack, interaction_id, written)
    modal.enter("label", "typed")
    if checked:
        modal.enter("tier", "gold")
        await modal.submit()
        await modal.painted()
    else:
        # Submitted from the screen as it was before the form wrote over it.
        await modal.change("tier", "gold")
        await modal.settled()
        await modal.submit()
    assert modal.drawn[1:] == ["label/1", f":warning: {_MISSHAPEN}", "tier/0", "code/1", f":warning: {_MISSHAPEN}"]
    assert (modal.entry("label"), modal.entry("code")) == ("now!", "no!")
    assert len(_reactions(stack, interaction_id)) == 1
    assert _unanswered(stack, interaction_id)


@pytest.mark.needs("setting:conversations:redis")
@pytest.mark.parametrize("checked", [pytest.param(False, id="at-once"), pytest.param(True, id="after-its-check")])
async def test_an_answer_that_does_not_fit_goes_on_in_the_conversation_the_question_landed_in(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str], checked: bool
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    runs_as, _token = await mint_admin_key(api, uniq)
    probe, reply, conversation = uniq("slack-passed-on"), uniq("slack-passed-on-reply"), _conversation()
    turn = f'{{key: "{probe}", value: ({{sender: .sender, words: .message}} | tostring)}}'
    async with recording_route(
        api,
        uniq("slack-passed-on-route").replace("_", "-"),
        channel="slack",
        connection_id=await connected_account(api, "slack", SLACK_TEAM),
        target_kind="tool",
        target_name="e2e_record",
        runs_as=runs_as,
        start_expr={"content": turn},
        reply_expr={"content": f'"{reply}"'},
    ):
        interaction_id, modal = await _reacting(
            stack,
            fake_slack,
            uniq,
            {"submitted": True} if checked else {"field_changed": ["tier"]},
            schema=_SHAPED,
            on_mismatch="bridge",
            lands_in=conversation,
        )
        modal.enter("label", "now!")
        modal.enter("tier", "gold")
        await modal.submit()
        if checked:
            await modal.painted()
            assert modal.drawn == [_SENT]
        else:
            assert modal.closed

        assert (await wait_one_send(fake_slack, reply))["channel"] == conversation
        (record,) = decoded_records(stack, probe)
        told = json.loads(record["value"])
        assert told["sender"] == conversation
        assert "now!" in told["words"]
        assert _unanswered(stack, interaction_id)


async def test_a_reply_in_the_conversation_the_question_landed_in_answers_it(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, root_token = media_bridge_stack
    question, answer = uniq("slack_landed_q"), uniq("slack_landed_a")
    async with asked(stack, fake_slack, question, auth=root_token, lands_in=_conversation()) as (task, post):
        inbound = fake_slack.build_inbound(
            signing_secret=signing_secret(stack),
            channel=post["channel"],
            thread_ts=post["ts"],
            text=answer,
            event_id=f"Ev{uuid.uuid4().hex}",
        )
        taken = await post_inbound(stack, SLACK_INBOUND_PATH, inbound)
        assert (taken.status_code, taken.json()) == (200, {"status": "forwarded"})
        assert await asyncio.wait_for(task, timeout=15.0) == answer


def _kept(stack: TaiStack, *keys: str) -> set[str]:
    """Those of ``keys`` the Slack channel holds now."""
    with redis_lib.Redis.from_url(stack.resources.redis_url) as store:
        return {key for key in keys if store.exists(f"channel:slack:{key}")}


def _kept_for(interaction_id: str, modal: SlackModal) -> tuple[str, str, str]:
    """What the channel holds for a form question open in ``modal`` alone."""
    return f"form:{interaction_id}", f"form-views:{interaction_id}", f"view:{modal.view_id}"


async def _end_outside_slack(stack: TaiStack, door: str, interaction_id: str, answer: Any, *kept: str) -> None:
    """End the question at its ``answer`` or ``cancel`` door, once the channel holds ``kept`` for it; every one of
    them is let go."""
    await await_true(lambda: _kept(stack, *kept) == set(kept), deadline=5.0, message=f"slack never held all of {kept}")
    body = {"answer": answer} if door == "answer" else None
    await stack.api(port=stack.port_b).post(f"/api/interactions/{interaction_id}/{door}", json=body)
    await await_true(lambda: not _kept(stack, *kept), deadline=15.0, message=f"slack never let go of all of {kept}")


async def _caller_told(task: asyncio.Task[object], door: str, interaction_id: str, answer: Any) -> None:
    """The caller waiting in ``task`` has ``answer`` from the ``answer`` door, or word of the ``cancel`` door's act."""
    if door == "cancel":
        await told_withdrawn(task, interaction_id)
    else:
        assert await asyncio.wait_for(task, timeout=15.0) == answer


async def _told_once(slack: FakeSlack, user: str, line: str) -> None:
    """``user`` alone was shown ``line``, once, in the conversation and in no thread of it."""
    told = await wait_ephemeral(slack, channel=SLACK_DEFAULT_RECIPIENT, user=user)
    assert told["text"] == line
    (call,) = slack.calls.named("chat.postEphemeral")
    assert "thread_ts" not in call.payload


@pytest.mark.parametrize(
    ("door", "wording", "texts", "line"),
    [
        pytest.param(
            "answer",
            {"form": {"title": "Details", "cancel": "Leave"}},
            {"question_unavailable": {"en": "It is settled."}},
            "It is settled.",
            id="answered",
        ),
        pytest.param("cancel", None, None, QUESTION_UNAVAILABLE_TEXT, id="cancelled"),
    ],
)
async def test_a_form_ended_outside_slack_is_let_go_and_tells_whoever_comes_late(
    media_bridge_stack: tuple[TaiStack, str],
    fake_slack: FakeSlack,
    uniq: Callable[[str], str],
    door: str,
    wording: dict[str, Any] | None,
    texts: dict[str, dict[str, str]] | None,
    line: str,
) -> None:
    stack, _root = media_bridge_stack
    question = uniq("slack_form_ended_q")
    answer = {"kind": "short", "label": uniq("slack_form_ended_label")}
    form = {"schema": _CONDITIONAL, "wording": wording, "call": _CALL_ENDED_AT[door]}
    async with (
        nullcontext() if texts is None else worded_slack_route(stack, uniq, texts),
        _asked_form(media_bridge_stack, fake_slack, question, **form) as (task, post),
    ):
        modal = await SlackModal.open(stack, fake_slack, post, user="U0ALICE")
        asked_as = asked_id(post)
        words = (modal.view["title"], modal.view["close"])
        await _end_outside_slack(stack, door, asked_as, answer, *_kept_for(asked_as, modal))
        await _caller_told(task, door, asked_as, answer)

        # The form still open says so at its next act, painted once.
        await modal.change("kind", "long")
        await modal.painted()
        assert modal.drawn == [line]
        assert (modal.view["title"], modal.view["close"]) == words
        assert "submit" not in modal.view
        assert [update["view_id"] for update in fake_slack.view_updates] == [modal.view_id]

        # The button opens no form any more.
        assert await tap(stack, fake_slack, post, open_button(post), user="U0CAROL") == {"status": "unavailable"}
        await _told_once(fake_slack, "U0CAROL", line)
        assert [view["id"] for view in fake_slack.views] == [modal.view_id]
        assert fake_slack.sends_matching(question) == [post]


async def test_back_on_a_form_ended_outside_slack_says_so(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    form = {"schema": _CONDITIONAL, "pages": _paged("kind", "label", "detail"), "call": withdrawn_ask_over}
    async with _asked_form(media_bridge_stack, fake_slack, uniq("slack_back_ended_q"), **form) as (task, post):
        modal = await SlackModal.open(stack, fake_slack, post)
        modal.enter("kind", "short")
        modal.enter("label", "typed")
        await modal.submit()
        assert modal.drawn[0] == "Check"
        await _end_outside_slack(stack, "cancel", asked_id(post), None, *_kept_for(asked_id(post), modal))
        await told_withdrawn(task, asked_id(post))
        await modal.back()
        assert await modal.painted() == [[QUESTION_UNAVAILABLE_TEXT]]
        assert "submit" not in modal.view


# The check runs on the form first, then again at the answer door, which has read the question's record by then.
@pytest.mark.parametrize("passed", [pytest.param(0, id="on-the-form"), pytest.param(1, id="at-the-door")])
async def test_a_form_ended_while_its_submit_is_checked_says_so(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str], passed: int
) -> None:
    stack, _root = media_bridge_stack
    interaction_id, modal = await _scripted(stack, fake_slack, uniq, {"submitted": True})
    for name, value in {"label": "typed", "tier": "gold"}.items():
        modal.enter(name, value)
    await modal.submit()
    for run in range(1, passed + 1):
        await wait_decoded_records(stack, f"form_reaction:{interaction_id}", count=run)
        answer_reactions(stack, interaction_id, {})
    await wait_decoded_records(stack, f"form_reaction:{interaction_id}", count=passed + 1)
    await _end_outside_slack(stack, "cancel", interaction_id, None, *_kept_for(interaction_id, modal))
    answer_reactions(stack, interaction_id, {})
    assert await modal.painted() == [[QUESTION_UNAVAILABLE_TEXT]]
    assert "submit" not in modal.view
    assert _unanswered(stack, interaction_id)


@pytest.mark.parametrize("door", ["answer", "cancel"])
async def test_an_options_question_ended_outside_slack_is_let_go_and_tells_whoever_comes_late(
    media_bridge_stack: tuple[TaiStack, str], fake_slack: FakeSlack, uniq: Callable[[str], str], door: str
) -> None:
    stack, root_token = media_bridge_stack
    question = uniq("slack_options_ended_q")
    ask = {"options": ["Red", "Blue"], "call": _CALL_ENDED_AT[door]}
    async with asked(stack, fake_slack, question, auth=root_token, **ask) as (task, post):
        asked_as = (await find_pending(stack, stack.port_b, root_token, question))["interaction_id"]
        kept = (f"thread-of:{asked_as}", f"corr:{SLACK_TEAM}:{post['channel']}:{post['ts']}")
        await _end_outside_slack(stack, door, asked_as, "Red", *kept)
        await _caller_told(task, door, asked_as, "Red")

        _red, blue = post["blocks"][-1]["elements"]
        assert await tap(stack, fake_slack, post, blue, user="U0CAROL") == {"status": "unavailable"}
        await _told_once(fake_slack, "U0CAROL", QUESTION_UNAVAILABLE_TEXT)
        assert fake_slack.sends_matching(question) == [post]
