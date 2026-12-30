"""Form-over-channel delivery on the backendless channel stack.

``ask(answer_format="form", schema=..., channel=...)`` renders a schema-driven
answer surface on the channels that advertise ``supports_form_delivery`` and refuses
loudly on one that does not:

* telegram carries a ``web_app`` button opening the callback door's schema-rendered form
  page; the page's POST resolves the ask (and a mismatched object is a 400 that leaves the
  ask answerable) — the callback form-page leg and the telegram web_app button in one flow;
* slack posts a Block Kit message whose button opens a modal, whose Submit is answered with its
  outcome: the review page, the fields again with the refused one's line under it, or, once the
  coerced typed dict is forwarded, the closed modal;
* twilio advertises no form delivery, so the ask is refused with a loud ``ValueError`` naming
  the channel BEFORE any state is written — nothing pending, nothing sent.

web's own in-chat form widget is driven through the web plugin's public routes in
``test_web_public_chat``. The whatsapp Flow + nfm_reply leg needs the conversations backend
and lives on the bridge stack (``tests/bridge/test_whatsapp_cloud``).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
import redis as redis_lib
from fastmcp.client.client import CallToolResult
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.asks import ask_over
from tai42_e2e.channel_stubs import FakeSlack, FakeTelegram, FakeTwilio
from tai42_e2e.pending_asks import is_pending
from tai42_e2e.probe_records import first_record
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.stack import TaiStack

from ._slack_support import SLACK_NEEDS, SlackModal, asked_id, open_button
from ._support import opened_page, post_callback, tool_content_text

pytestmark = [
    pytest.mark.backendless,
    # Form delivery over telegram/slack rides their recording stub; under a real selection of
    # either the plugin talks to the live vendor and these captures never land.
    pytest.mark.leg("mock", "telegram", "slack"),
]

# The smallest form answer schema exercising every rendered control kind these legs assert on:
# a plain text field, an integer field, and two ``inputMode`` string fields — ``contact`` draws
# the email keyboard/control each channel has for it, ``code`` the numeric keyboard — all required
# (a wrong-typed field is the 400 negative). ``inputMode`` only picks the control: the value is
# always the typed string (``code`` keeps ``"007"``, never coerced to a number).
_FORM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "label": {"type": "string"},
        "amount": {"type": "integer"},
        "contact": {"type": "string", "inputMode": "email"},
        "code": {"type": "string", "inputMode": "numeric"},
    },
    "required": ["label", "amount", "contact", "code"],
}


# A schema carrying the new form controls, to prove each channel's documented DEGRADE of a
# control it has no native widget for. ``colour`` a chips string enum, ``tags`` a chips array,
# ``notes`` a textarea string with a drawn maximum, ``start``/``end`` a rangeStart date pair.
_CONTROLS_SCHEMA = {
    "type": "object",
    "properties": {
        "colour": {"type": "string", "enum": ["red", "green", "blue"], "control": "chips"},
        "tags": {"type": "array", "items": {"type": "string", "enum": ["a", "b", "c"]}, "control": "chips"},
        "notes": {"type": "string", "control": "textarea", "maxLength": 500},
        "start": {"type": "string", "format": "date"},
        "end": {"type": "string", "format": "date", "rangeStart": "start", "minDays": 1, "maxDays": 30},
    },
}


@pytest.mark.needs(
    "kind:channels:telegram",
    "topology:replicas",
    "helper:channel-fake:telegram",
    "setting:CHANNEL_TELEGRAM_DEFAULT_RECIPIENT",
    "setting:TAI_PUBLIC_BASE_URL",
)
async def test_form_over_telegram_web_app_button_and_the_callback_form_page(
    channel_stack: TaiStack, fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("tg_form_q")
    good_answer = {"label": uniq("tg_form_label"), "amount": 7, "contact": "alice@example.com", "code": "007"}

    ask_task = asyncio.create_task(
        ask_over(
            stack.mcp(port=stack.port_a),
            {"question": question, "channel": "telegram", "answer_format": "form", "schema": _FORM_SCHEMA},
        )
    )
    try:
        record = await wait_one_send(fake_telegram, question)
        # A form question rides a web_app button opening the schema-rendered callback page as
        # an in-chat webview — no ForceReply correlation, unlike a text/select ask.
        button = record["reply_markup"]["inline_keyboard"][0][0]
        assert button["text"] == "Fill form"
        callback_url = button["web_app"]["url"]
        assert "/api/interactions/callback/" in callback_url
        assert callback_url.startswith(stack.origin(stack.port_b))

        # GET renders the schema as a form page (a GET never mutates state).
        page = await opened_page(callback_url)
        assert page.status_code == 200, page.text
        assert "text/html" in page.headers["content-type"]
        assert 'id="askform"' in page.text
        assert 'data-field="label"' in page.text
        assert 'data-field="amount"' in page.text
        # The inputMode fields draw their HTML keyboards as a hint on a plain text input, so the
        # value stays what was typed (the "007" survives, uncoerced).
        assert (
            '<input data-field="contact" data-kind="string" type="text" inputmode="email" required dir="auto">'
            in page.text
        )
        assert (
            '<input data-field="code" data-kind="string" type="text" inputmode="numeric" required dir="auto">'
            in page.text
        )

        # A mismatched object is refused with the door's 400 — the plain sentence for the first
        # failing field and its name, which the page pins under that field — and the ask stays answerable.
        bad = await post_callback(callback_url, json.dumps({"answer": {"label": "x", "amount": "nope"}}).encode())
        assert bad.status_code == 400, bad.text
        assert bad.json()["error"] == "Enter a whole number"
        assert bad.json()["field"] == "amount"
        assert await is_pending(stack, stack.port_a, None, question)
        assert not ask_task.done()

        # A conforming object POSTed by the form page resolves the ask with the typed dict.
        good = await post_callback(callback_url, json.dumps({"answer": good_answer}).encode())
        assert good.status_code == 200, good.text
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_wait(ask_task)

    assert resolved == good_answer
    assert not await is_pending(stack, stack.port_b, None, question)
    # A form is a Tier-1 send (no inbound correlation): still exactly one send, ever.
    assert len(fake_telegram.sends_matching(question)) == 1


@pytest.mark.needs(
    "kind:channels:telegram",
    "topology:replicas",
    "helper:channel-fake:telegram",
    "setting:CHANNEL_TELEGRAM_DEFAULT_RECIPIENT",
    "setting:TAI_PUBLIC_BASE_URL",
)
async def test_form_over_telegram_web_app_button_reads_the_caller_open_label(
    channel_stack: TaiStack, fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("tg_openlbl_q")

    ask_task = asyncio.create_task(
        ask_over(
            stack.mcp(port=stack.port_a),
            {
                "question": question,
                "channel": "telegram",
                "answer_format": "form",
                "schema": _FORM_SCHEMA,
                "wording": {"form": {"open": "Open the form"}},
            },
        )
    )
    try:
        record = await wait_one_send(fake_telegram, question)
        button = record["reply_markup"]["inline_keyboard"][0][0]
        # The web_app button opening the form draws the caller's open label, not the default.
        assert button["text"] == "Open the form"
        assert "web_app" in button
    finally:
        await cancel_and_wait(ask_task)


@pytest.mark.needs(
    "kind:channels:telegram",
    "topology:replicas",
    "helper:channel-fake:telegram",
    "setting:CHANNEL_TELEGRAM_DEFAULT_RECIPIENT",
    "setting:TAI_PUBLIC_BASE_URL",
)
async def test_confirm_over_telegram_tier1_url_button_reads_the_caller_open_label(
    channel_stack: TaiStack, fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("tg_confirm_q")

    ask_task = asyncio.create_task(
        ask_over(
            stack.mcp(port=stack.port_a),
            {
                "question": question,
                "channel": "telegram",
                "answer_format": "confirm",
                "wording": {"answer": {"open": "Review and sign"}},
            },
        )
    )
    try:
        record = await wait_one_send(fake_telegram, question)
        button = record["reply_markup"]["inline_keyboard"][0][0]
        # A confirm (Tier-1) ask opens its answer page through a url button reading the caller's open.
        assert button["text"] == "Review and sign"
        assert "url" in button
    finally:
        await cancel_and_wait(ask_task)


@pytest.mark.needs(
    "kind:channels:telegram",
    "topology:replicas",
    "helper:channel-fake:telegram",
    "setting:CHANNEL_TELEGRAM_DEFAULT_RECIPIENT",
)
async def test_text_over_telegram_force_reply_reads_the_caller_reply_hint(
    channel_stack: TaiStack, fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("tg_text_q")

    ask_task = asyncio.create_task(
        ask_over(
            stack.mcp(port=stack.port_a),
            {
                "question": question,
                "channel": "telegram",
                "answer_format": "text",
                "wording": {"answer": {"reply_hint": "Type your reply"}},
            },
        )
    )
    try:
        record = await wait_one_send(fake_telegram, question)
        reply_markup = record["reply_markup"]
        # A plain text ask (no options) draws a force_reply whose placeholder is the caller's hint.
        assert reply_markup["force_reply"] is True
        assert reply_markup["input_field_placeholder"] == "Type your reply"
    finally:
        await cancel_and_wait(ask_task)


@pytest.mark.needs(
    "kind:channels:telegram",
    "topology:replicas",
    "helper:channel-fake:telegram",
    "setting:CHANNEL_TELEGRAM_DEFAULT_RECIPIENT",
)
async def test_text_over_telegram_draws_the_caller_deadline_line(
    channel_stack: TaiStack, fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("tg_deadline_q")

    ask_task = asyncio.create_task(
        ask_over(
            stack.mcp(port=stack.port_a),
            {
                "question": question,
                "channel": "telegram",
                "answer_format": "text",
                "wording": {"lines": {"deadline": "Respond by {deadline} please."}},
            },
        )
    )
    try:
        record = await wait_one_send(fake_telegram, question)
        # Telegram draws the deadline line under every question; the caller's wording.lines.deadline
        # replaces the platform default, its {deadline} token filled with the channel's own instant.
        assert "Respond by " in record["text"]
        assert "(Answer before" not in record["text"]
        assert "{deadline}" not in record["text"]
    finally:
        await cancel_and_wait(ask_task)


@pytest.mark.needs(
    "kind:channels:telegram",
    "topology:replicas",
    "helper:channel-fake:telegram",
    "setting:CHANNEL_TELEGRAM_DEFAULT_RECIPIENT",
    "setting:TAI_PUBLIC_BASE_URL",
)
async def test_form_over_telegram_callback_page_draws_the_caller_chrome_and_sentences(
    channel_stack: TaiStack, fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("tg_chrome_q")

    ask_task = asyncio.create_task(
        ask_over(
            stack.mcp(port=stack.port_a),
            {
                "question": question,
                "channel": "telegram",
                "answer_format": "form",
                "schema": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string"},
                        "size": {"type": "string", "enum": ["xs", "s", "m", "l", "xl", "xxl"]},
                    },
                    "required": ["label"],
                },
                "wording": {
                    "form": {
                        "title": "Tom & Jerry <sign>",
                        "submit": "Send answers",
                        "back": "Go back",
                        "error_line": "Please check the form",
                        "update_failed": "Could not refresh: {reason}",
                        "fields": {
                            "label": {"required": "Write a label"},
                            "size": {"choice_label": "Choose a size"},
                        },
                    },
                    "answer": {"rejected": "We could not accept that: {reason}"},
                    "status": {"unavailable": "This form is closed."},
                    "answer_page": {
                        "submitted": {"heading": "All set", "text": "Thanks for answering."},
                        "form": {
                            "failed": "That did not send.",
                            "network_error": "No connection — try again.",
                            "choose_one": "Pick at least one.",
                            "date_unavailable": "That date is taken.",
                        },
                    },
                },
            },
        )
    )
    try:
        record = await wait_one_send(fake_telegram, question)
        callback_url = record["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"]
        page = await opened_page(callback_url)
        assert page.status_code == 200, page.text
        # The caller's form title heads the page (<title> and <h1>), HTML-escaped.
        assert "Tom &amp; Jerry &lt;sign&gt;" in page.text
        # A page-less form's single step carries the caller's submit label; the Back button its text.
        assert 'data-button-label="Send answers"' in page.text
        assert ">Go back</button>" in page.text
        # The refusal, the page's own validation/error sentences, and the submitted-state copy ride
        # escaped data-* attributes the submit script reads; each is present only when set.
        # The long-enum field renders a <select> whose empty-state prompt is the caller's choice_label.
        assert '<option value="">Choose a size</option>' in page.text
        # The required field's control carries the caller's sentence, which the page pins under it
        # when the step is sent empty.
        assert 'data-required="Write a label"' in page.text
        assert 'data-text-rejected="We could not accept that: {reason}"' in page.text
        assert 'data-text-failed="That did not send."' in page.text
        assert 'data-text-network_error="No connection — try again."' in page.text
        assert 'data-text-update_failed="Could not refresh: {reason}"' in page.text
        assert 'data-text-choose_one="Pick at least one."' in page.text
        assert 'data-text-date_unavailable="That date is taken."' in page.text
        assert 'data-submitted-heading="All set"' in page.text
        assert 'data-submitted-text="Thanks for answering."' in page.text
    finally:
        await cancel_and_wait(ask_task)


def _ask_task(stack: TaiStack, question: str, **arguments: Any) -> asyncio.Task[object]:
    """Ask ``question`` as a slack form on replica A; the task resolves with the answer."""
    form = {"question": question, "channel": "slack", "answer_format": "form", **arguments}
    return asyncio.create_task(ask_over(stack.mcp(port=stack.port_a), form))


def _fill(modal: SlackModal, answer: dict[str, Any]) -> None:
    for name, value in answer.items():
        modal.enter(name, value)


@pytest.mark.needs(*SLACK_NEEDS)
async def test_form_over_slack_opens_a_modal_and_a_view_submission_answers(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("slack_form_q")
    typed = {"label": uniq("slack_form_label"), "amount": "5", "contact": "alice@example.com", "code": "007"}

    ask_task = _ask_task(stack, question, schema=_FORM_SCHEMA)
    try:
        post = await wait_one_send(fake_slack, question)
        # The tap on the message's button opens the modal, which carries the question's id.
        modal = await SlackModal.open(stack, fake_slack, post)
        assert modal.view["callback_id"] == "tai42_form_submit"
        assert json.loads(modal.view["private_metadata"])["id"] == asked_id(post)

        # The inputMode fields pick Slack's controls: email -> email_text_input (Slack's own
        # built-in check); numeric has no Slack keyboard hint, so it degrades to plain_text_input
        # and the typed string arrives verbatim.
        assert modal.fields == ["label/0", "amount/0", "contact/0", "code/0"]
        assert modal.element("contact")["type"] == "email_text_input"
        assert modal.element("code")["type"] == "plain_text_input"

        # The submitted entries are coerced per the schema (amount "5" -> 5), and the accepted
        # answer closes the modal.
        _fill(modal, typed)
        await modal.submit()
        assert modal.closed
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_wait(ask_task)

    assert resolved == {**typed, "amount": 5}
    assert not await is_pending(stack, stack.port_b, None, question)


# A schema whose two fields exercise slack's native date/time controls end to end.
_SLACK_DATE_TIME_SCHEMA = {
    "type": "object",
    "properties": {
        "on": {"type": "string", "format": "date"},
        "at": {"type": "string", "format": "time"},
    },
    "required": ["on", "at"],
}


@pytest.mark.needs(*SLACK_NEEDS)
async def test_form_over_slack_renders_native_date_and_time_pickers(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("slack_dt_form_q")
    good_answer = {"on": "2026-01-31", "at": "09:05"}

    ask_task = _ask_task(stack, question, schema=_SLACK_DATE_TIME_SCHEMA)
    try:
        modal = await SlackModal.open(stack, fake_slack, await wait_one_send(fake_slack, question))
        # The date field renders a native datepicker, the time field a native timepicker.
        assert modal.element("on")["type"] == "datepicker"
        assert modal.element("at")["type"] == "timepicker"

        # The picked values resolve the ask as the ISO strings unchanged (no coercion).
        _fill(modal, good_answer)
        await modal.submit()
        assert modal.closed
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_wait(ask_task)

    assert resolved == good_answer
    assert not await is_pending(stack, stack.port_b, None, question)


@pytest.mark.needs(*SLACK_NEEDS)
async def test_form_over_slack_draws_the_caller_chrome_labels(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("slack_chrome_q")
    pages = [
        {
            "title": "Only",
            "elements": [{"kind": "field", "name": name} for name in _FORM_SCHEMA["properties"]],
            "button_label": "Send request",
        }
    ]

    ask_task = _ask_task(
        stack,
        question,
        schema=_FORM_SCHEMA,
        pages=pages,
        wording={"form": {"open": "Open it", "cancel": "Dismiss", "title": "Please fill this in"}},
    )
    try:
        post = await wait_one_send(fake_slack, question)
        # The posted open-form button draws the caller's open label.
        assert open_button(post)["text"]["text"] == "Open it"
        view = (await SlackModal.open(stack, fake_slack, post)).view
        # The modal's chrome carries the caller's words: the title from wording.form.title, the close
        # from wording.form.cancel, the one submit from the last page's button_label.
        assert view["title"]["text"] == "Please fill this in"
        assert view["close"]["text"] == "Dismiss"
        assert view["submit"]["text"] == "Send request"
    finally:
        await cancel_and_wait(ask_task)


@pytest.mark.needs(*SLACK_NEEDS)
async def test_form_over_slack_draws_a_display_element_between_the_fields_it_sits_between(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("slack_between_q")
    pages = [
        {
            "title": "Details",
            "elements": [
                {"kind": "field", "name": "label"},
                {"kind": "field", "name": "amount"},
                {"kind": "body", "text": "Between the fields"},
                {"kind": "field", "name": "contact"},
                {"kind": "field", "name": "code"},
            ],
        }
    ]

    ask_task = _ask_task(stack, question, schema=_FORM_SCHEMA, pages=pages)
    try:
        modal = await SlackModal.open(stack, fake_slack, await wait_one_send(fake_slack, question))
        # The modal's blocks keep the page's element order: the question leads, then the page's
        # title, and the body sits between the second and the third field.
        assert modal.drawn == [
            question,
            "Details",
            "label/0",
            "amount/0",
            "Between the fields",
            "contact/0",
            "code/0",
        ]
    finally:
        await cancel_and_wait(ask_task)


# A schema whose one choice field carries more than RADIO_OPTION_THRESHOLD (5) options, so Slack
# draws it as a ``static_select`` — the only choice control with a placeholder slot.
_SELECT_PLACEHOLDER_SCHEMA = {
    "type": "object",
    "properties": {"pick": {"type": "string", "enum": ["a", "b", "c", "d", "e", "f"]}},
}


@pytest.mark.needs(*SLACK_NEEDS)
async def test_form_over_slack_page_less_submit_and_select_placeholder(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("slack_pl_q")

    ask_task = _ask_task(
        stack,
        question,
        schema=_SELECT_PLACEHOLDER_SCHEMA,
        wording={"form": {"submit": "Send it", "fields": {"pick": {"choice_label": "Pick one"}}}},
    )
    try:
        modal = await SlackModal.open(stack, fake_slack, await wait_one_send(fake_slack, question))
        # A page-less form's one submit reads the caller's wording.form.submit (no page carries it).
        assert modal.view["submit"]["text"] == "Send it"
        # The long choice draws a static_select whose placeholder is the field's caller choice_label.
        element = modal.element("pick")
        assert element["type"] == "static_select"
        assert element["placeholder"]["text"] == "Pick one"
    finally:
        await cancel_and_wait(ask_task)


@pytest.mark.needs(*SLACK_NEEDS)
async def test_form_over_slack_review_page_draws_the_caller_empty_line(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("slack_review_q")
    pages = [
        {"title": "Fill", "elements": [{"kind": "field", "name": "label"}]},
        {"title": "Review", "elements": [], "kind": "review"},
    ]

    ask_task = _ask_task(
        stack,
        question,
        schema={"type": "object", "properties": {"label": {"type": "string"}}},
        pages=pages,
        wording={"form": {"review_empty": "Nothing filled in yet."}},
    )
    try:
        modal = await SlackModal.open(stack, fake_slack, await wait_one_send(fake_slack, question))
        assert modal.drawn == [question, "Fill", "label/0"]
        # Submitting the empty fields brings the review page, whose readback is the caller's
        # wording.form.review_empty line; nothing is answered yet.
        await modal.submit()
        assert modal.drawn == ["Review", "Nothing filled in yet.", "Back"]
        assert await is_pending(stack, stack.port_b, None, question)
    finally:
        await cancel_and_wait(ask_task)


@pytest.mark.needs(*SLACK_NEEDS)
async def test_form_over_slack_rejected_submission_shows_the_caller_inline_error(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("slack_reject_q")
    label = uniq("slack_reject_label")

    ask_task = _ask_task(stack, question, schema=_FORM_SCHEMA, wording={"answer": {"rejected": "Rejected: {reason}"}})
    try:
        modal = await SlackModal.open(stack, fake_slack, await wait_one_send(fake_slack, question))
        # An amount that is no integer is refused by the answer door and re-answerable: the fields
        # are drawn again, every entry kept, with the caller's wording.answer.rejected under the
        # refused field, its {reason} token taking the door's own reason.
        _fill(modal, {"label": label, "amount": "not-a-number", "contact": "alice@example.com", "code": "007"})
        await modal.submit()
        assert modal.under("amount") == ":warning: Rejected: Enter a whole number"
        assert [modal.under(name) for name in ("label", "contact", "code")] == [None, None, None]
        assert modal.entry("label") == label

        modal.enter("amount", "5")
        await modal.submit()
        assert modal.closed
        resolved = await asyncio.wait_for(ask_task, timeout=15.0)
    finally:
        await cancel_and_wait(ask_task)
    assert resolved == {"label": label, "amount": 5, "contact": "alice@example.com", "code": "007"}


@pytest.mark.needs(*SLACK_NEEDS)
async def test_form_over_slack_submit_after_the_record_is_gone_shows_the_caller_unavailable_line(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("slack_gone_q")
    unavailable = "This form is closed now."

    ask_task = _ask_task(stack, question, schema=_FORM_SCHEMA, wording={"status": {"unavailable": unavailable}})
    try:
        post = await wait_one_send(fake_slack, question)
        modal = await SlackModal.open(stack, fake_slack, post)
        # The form record lapses while the modal is open: the submit can no longer reach the
        # question, and the modal reads the caller's status.unavailable line, which the open view
        # carries itself.
        with redis_lib.Redis.from_url(stack.resources.redis_url) as store:
            assert store.delete(f"channel:slack:form:{asked_id(post)}") == 1
        _fill(modal, {"label": "x", "amount": "5", "contact": "alice@example.com", "code": "007"})
        await modal.submit()
        assert modal.drawn == [unavailable]
        assert "submit" not in modal.view
    finally:
        await cancel_and_wait(ask_task)


@pytest.mark.needs(*SLACK_NEEDS)
async def test_form_over_slack_degrades_the_new_controls(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("slack_degrade_q")

    ask_task = _ask_task(stack, question, schema=_CONTROLS_SCHEMA)
    try:
        modal = await SlackModal.open(stack, fake_slack, await wait_one_send(fake_slack, question))
        # Slack has no chip input, so chips degrade to the default choice control — a string chips
        # to radio_buttons, an array chips to checkboxes (both documented degrades).
        assert modal.element("colour")["type"] == "radio_buttons"
        assert modal.element("tags")["type"] == "checkboxes"
        # A textarea draws a multiline plain_text_input carrying the declared maximum (Slack's own
        # in-modal length check then shows and enforces it).
        notes = modal.element("notes")
        assert notes["type"] == "plain_text_input"
        assert notes["multiline"] is True
        assert notes["max_length"] == 500
        # Slack has no range control, so a rangeStart pair draws two independent datepickers.
        assert modal.element("start")["type"] == "datepicker"
        assert modal.element("end")["type"] == "datepicker"
    finally:
        await cancel_and_wait(ask_task)


@pytest.mark.needs("kind:channels:twilio", "topology:replicas", "helper:channel-fake:twilio")
async def test_form_to_a_non_advertising_channel_is_refused_and_persists_nothing(
    channel_stack: TaiStack, fake_twilio: FakeTwilio, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("twilio_form_q")

    # twilio advertises no ``supports_form_delivery`` — a form ask is refused with a loud
    # ValueError naming the channel, raised BEFORE any state is written.
    async with stack.mcp(port=stack.port_a) as mcp:
        result = await mcp.call_tool(
            "ask",
            {"question": question, "channel": "twilio", "answer_format": "form", "schema": _FORM_SCHEMA},
            raise_on_error=False,
        )
    assert result.is_error
    detail = tool_content_text(result)
    assert "does not deliver form questions" in detail
    assert "twilio" in detail
    # The refusal is pre-persist and pre-send: nothing is pending, and no SMS was sent.
    assert not await is_pending(stack, stack.port_b, None, question)
    assert fake_twilio.sends_matching(question) == []


# The ask-less form a ``notify_user`` send carries: a schema, a prefill + per-send options, and a
# stepped page layout — the same FormData/FormPage vocabulary the ask path uses.
_NOTIFY_FORM_SCHEMA = {
    "type": "object",
    "required": ["label"],
    "properties": {
        "label": {"type": "string"},
        "color": {"type": "string", "enum": ["red", "blue"]},
        "count": {"type": "integer"},
    },
}


async def _notify(stack: TaiStack, arguments: dict) -> CallToolResult:
    async with stack.mcp(port=stack.port_a) as mcp:
        return await mcp.call_tool("notify_user", arguments, raise_on_error=False)


@pytest.mark.needs("store:redis", "setting:tai42_e2e_fixtures.stub_form_channel")
async def test_notify_form_over_a_channel_carries_the_prefilled_values_and_pages(
    channel_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    recipient = uniq("nf-rcpt")
    label = uniq("nf-label")
    data = {
        "values": {"label": label, "color": "blue"},
        "options": {"color": [{"value": "blue", "label": "Blue"}, {"value": "red", "label": "Red"}]},
    }
    pages = [
        {"title": "Who", "elements": [{"kind": "field", "name": "label"}, {"kind": "field", "name": "color"}]},
        {"title": "How many", "elements": [{"kind": "field", "name": "count"}]},
    ]

    result = await _notify(
        stack,
        {
            "message": uniq("nf-msg"),
            "channel": "stub_form",
            "recipient": recipient,
            "schema": _NOTIFY_FORM_SCHEMA,
            "data": data,
            "pages": pages,
        },
    )
    assert not result.is_error, result

    form = await first_record(
        stack, f"notify_form:{recipient}", deadline=15.0, message="the form notification was never delivered"
    )
    # The delivered form carries the prefilled values and the stepped pages the send named.
    assert form["data"]["values"] == {"label": label, "color": "blue"}, form
    assert [[e["name"] for e in p["elements"]] for p in form["pages"]] == [["label", "color"], ["count"]], form
    assert form["schema"] == _NOTIFY_FORM_SCHEMA, form


@pytest.mark.needs("store:redis", "setting:tai42_e2e_fixtures.stub_form_channel")
async def test_notify_form_bad_prefill_and_bad_page_are_refused_and_nothing_sent(
    channel_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack

    # A ``values`` key the schema does not declare is refused, naming the field; nothing delivered.
    bad_rcpt = uniq("nf-bad-rcpt")
    bad_values = await _notify(
        stack,
        {
            "message": uniq("nf-bad"),
            "channel": "stub_form",
            "recipient": bad_rcpt,
            "schema": _NOTIFY_FORM_SCHEMA,
            "data": {"values": {"ghost": "x"}},
        },
    )
    assert bad_values.is_error
    assert "ghost" in json.dumps([b.model_dump(mode="json") for b in (bad_values.content or [])])
    assert stack.records(f"notify_form:{bad_rcpt}") == []

    # A ``pages`` layout omitting a declared property is refused the same way, naming it.
    bad_page_rcpt = uniq("nf-badpage-rcpt")
    bad_page = await _notify(
        stack,
        {
            "message": uniq("nf-badpage"),
            "channel": "stub_form",
            "recipient": bad_page_rcpt,
            "schema": _NOTIFY_FORM_SCHEMA,
            "pages": [
                {"title": "Only", "elements": [{"kind": "field", "name": "label"}, {"kind": "field", "name": "color"}]}
            ],
        },
    )
    assert bad_page.is_error
    assert "count" in json.dumps([b.model_dump(mode="json") for b in (bad_page.content or [])])
    assert stack.records(f"notify_form:{bad_page_rcpt}") == []


@pytest.mark.needs("store:redis", "setting:tai42_e2e_fixtures.stub_form_channel")
async def test_notify_form_records_the_caller_wording(channel_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    stack = channel_stack
    recipient = uniq("nf-chrome-rcpt")

    # An ask-less form notify carries the caller's form chrome via the wording catalogue — the
    # buttons that are not a page's and the form heading — which the delivered notification records.
    result = await _notify(
        stack,
        {
            "message": uniq("nf-chrome-msg"),
            "channel": "stub_form",
            "recipient": recipient,
            "schema": _NOTIFY_FORM_SCHEMA,
            "wording": {
                "form": {"open": "Open form", "cancel": "Not now", "back": "Go back", "title": "Tell us about it"}
            },
        },
    )
    assert not result.is_error, result

    form = await first_record(
        stack, f"notify_form:{recipient}", deadline=15.0, message="the form notification was never delivered"
    )
    assert form["wording"]["form"]["open"] == "Open form", form
    assert form["wording"]["form"]["cancel"] == "Not now", form
    assert form["wording"]["form"]["back"] == "Go back", form
    assert form["wording"]["form"]["title"] == "Tell us about it", form
