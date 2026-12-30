"""A date range with a time on each end, over the callback form page and Slack's modal.

Each end of a range of two ``date`` fields may pair with a ``format: time`` field naming it in
``timeOf``. These legs drive the real doors on the backendless channel stack:

* the callback form page (opened from telegram's ``web_app`` button) draws the four controls in
  drawing order, start date, start time, end date, end time, whatever order the schema declares
  them in, and carries the caller's ``invalid`` words for the page's own time check; the answer
  door refuses a same-day earlier end time on the END's time field with the platform's sentence
  and resolves a later one with four plain strings; a range of two ``date-time`` ends is ordered
  by instant at the door;
* slack's modal draws each ``timepicker`` right after its date's ``datepicker``, and a Submit with
  an earlier same-day end time is answered with the fields again, the refusal under the END time
  alone (the caller's ``wording.answer.rejected`` wrapping it).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.asks import ask_over
from tai42_e2e.channel_stubs import FakeSlack, FakeTelegram
from tai42_e2e.pending_asks import is_pending
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.stack import TaiStack

from ._slack_support import SLACK_NEEDS, SlackModal
from ._support import opened_page, post_callback

pytestmark = [
    pytest.mark.backendless,
    # These legs read the recording stubs; under a real telegram/slack selection the plugin
    # talks to the live vendor and the captures never land.
    pytest.mark.leg("mock", "telegram", "slack"),
]

_TIME_ORDER = "The end time must be on or after the start time"

# The times are declared LAST, so every surface's drawing order has to move each one up to
# right after its date.
_TIMED_RANGE = {
    "type": "object",
    "properties": {
        "start": {"type": "string", "format": "date", "title": "From"},
        "end": {"type": "string", "format": "date", "title": "To", "rangeStart": "start"},
        "start_time": {"type": "string", "format": "time", "title": "From time", "timeOf": "start"},
        "end_time": {"type": "string", "format": "time", "title": "To time", "timeOf": "end"},
    },
    "required": ["start", "end", "start_time", "end_time"],
}

_INSTANT_RANGE = {
    "type": "object",
    "properties": {
        "start": {"type": "string", "format": "date-time"},
        "end": {"type": "string", "format": "date-time", "rangeStart": "start"},
    },
    "required": ["start", "end"],
}

_TELEGRAM_NEEDS = (
    "kind:channels:telegram",
    "topology:replicas",
    "helper:channel-fake:telegram",
    "setting:CHANNEL_TELEGRAM_DEFAULT_RECIPIENT",
    "setting:TAI_PUBLIC_BASE_URL",
)


def _ask_task(stack: TaiStack, arguments: dict[str, Any]) -> asyncio.Task[object]:
    """Start an ``ask`` on replica A; the task resolves with the answer."""

    return asyncio.create_task(ask_over(stack.mcp(port=stack.port_a), arguments))


async def _callback_page(fake_telegram: FakeTelegram, question: str) -> tuple[str, str]:
    """The callback URL behind the form question's web_app button, and the page it serves."""
    record = await wait_one_send(fake_telegram, question)
    callback_url = record["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"]
    page = await opened_page(callback_url)
    assert page.status_code == 200, page.text
    return callback_url, page.text


def _control_tag(page: str, field: str) -> str:
    """The opening tag of the control drawn for ``field`` on the page."""
    start = page.index(f'data-field="{field}"')
    return page[page.rindex("<", 0, start) : page.index(">", start) + 1]


@pytest.mark.needs(*_TELEGRAM_NEEDS)
async def test_callback_page_draws_each_time_after_its_date_and_the_door_orders_by_time(
    channel_stack: TaiStack, fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("tg_timed_range_q")
    task = _ask_task(
        stack, {"question": question, "channel": "telegram", "answer_format": "form", "schema": _TIMED_RANGE}
    )
    try:
        callback_url, page = await _callback_page(fake_telegram, question)
        # One group, four controls in drawing order (DOM order is the tab order).
        drawn = [page.index(f'data-field="{name}"') for name in ("start", "start_time", "end", "end_time")]
        assert drawn == sorted(drawn), drawn
        end_time = _control_tag(page, "end_time")
        assert 'data-time-of="end"' in end_time
        assert 'data-range-start-time="start_time"' in end_time
        assert f'data-msg-range_order="{_TIME_ORDER}"' in end_time

        # A same-day earlier end time is refused on the END's time field; the ask stays answerable.
        early = {"start": "2026-03-01", "end": "2026-03-01", "start_time": "10:00", "end_time": "09:00"}
        refused = await post_callback(callback_url, json.dumps({"answer": early}).encode())
        assert refused.status_code == 400, refused.text
        assert refused.json()["error"] == _TIME_ORDER
        assert refused.json()["field"] == "end_time"
        assert await is_pending(stack, stack.port_a, None, question)

        # A later end time on the same day resolves the ask with the four plain strings.
        later = {**early, "end_time": "10:30"}
        accepted = await post_callback(callback_url, json.dumps({"answer": later}).encode())
        assert accepted.status_code == 200, accepted.text
        resolved = await asyncio.wait_for(task, timeout=15.0)
    finally:
        await cancel_and_wait(task)
    assert resolved == later


@pytest.mark.needs(*_TELEGRAM_NEEDS)
async def test_callback_page_carries_the_caller_words_for_the_time_order(
    channel_stack: TaiStack, fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("tg_timed_words_q")
    words = "Pick an end time after the start"
    task = _ask_task(
        stack,
        {
            "question": question,
            "channel": "telegram",
            "answer_format": "form",
            "schema": _TIMED_RANGE,
            "wording": {"form": {"fields": {"end_time": {"invalid": words}}}},
        },
    )
    try:
        callback_url, page = await _callback_page(fake_telegram, question)
        # The page shows the caller's words in place of the time sentence it checks in the form.
        assert f'data-invalid="{words}"' in _control_tag(page, "end_time")
        # The answer door, checking every shape again, refuses with the platform's sentence.
        early = {"start": "2026-03-01", "end": "2026-03-01", "start_time": "10:00", "end_time": "09:00"}
        refused = await post_callback(callback_url, json.dumps({"answer": early}).encode())
        assert refused.status_code == 400, refused.text
        assert refused.json()["error"] == _TIME_ORDER
        assert refused.json()["field"] == "end_time"
    finally:
        await cancel_and_wait(task)


@pytest.mark.needs(*_TELEGRAM_NEEDS)
async def test_answer_door_orders_two_date_time_ends_by_instant(
    channel_stack: TaiStack, fake_telegram: FakeTelegram, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("tg_instant_range_q")
    task = _ask_task(
        stack, {"question": question, "channel": "telegram", "answer_format": "form", "schema": _INSTANT_RANGE}
    )
    try:
        callback_url, page = await _callback_page(fake_telegram, question)
        # The page leaves the instant order to the answer door.
        assert "data-range-instant" in _control_tag(page, "end")
        early = {"start": "2026-03-01T10:00:00Z", "end": "2026-03-01T09:00:00Z"}
        refused = await post_callback(callback_url, json.dumps({"answer": early}).encode())
        assert refused.status_code == 400, refused.text
        assert refused.json()["error"] == _TIME_ORDER
        assert refused.json()["field"] == "end"
        assert await is_pending(stack, stack.port_a, None, question)
    finally:
        await cancel_and_wait(task)


_EARLY_END = {"start": "2026-03-01", "start_time": "10:00", "end": "2026-03-01", "end_time": "09:00"}


@pytest.mark.needs(*SLACK_NEEDS)
async def test_slack_modal_draws_each_timepicker_after_its_date_and_pins_the_time_order(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("slack_timed_range_q")
    task = _ask_task(stack, {"question": question, "channel": "slack", "answer_format": "form", "schema": _TIMED_RANGE})
    try:
        modal = await SlackModal.open(stack, fake_slack, await wait_one_send(fake_slack, question))
        assert modal.fields == ["start/0", "start_time/0", "end/0", "end_time/0"]
        assert [modal.element(name)["type"] for name in _EARLY_END] == ["datepicker", "timepicker"] * 2

        for name, value in _EARLY_END.items():
            modal.enter(name, value)
        await modal.submit()
        assert modal.under("end_time") == f":warning: {_TIME_ORDER}"
        assert [modal.under(name) for name in ("start", "start_time", "end")] == [None, None, None]

        # The fields drawn again keep what was picked, so the end time alone is picked anew.
        modal.enter("end_time", "10:30")
        await modal.submit()
        assert modal.closed
        resolved = await asyncio.wait_for(task, timeout=15.0)
    finally:
        await cancel_and_wait(task)
    assert resolved == {**_EARLY_END, "end_time": "10:30"}
    assert not await is_pending(stack, stack.port_b, None, question)


@pytest.mark.needs(*SLACK_NEEDS)
async def test_slack_time_order_refusal_reads_the_caller_rejected_wrapper(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("slack_timed_words_q")
    task = _ask_task(
        stack,
        {
            "question": question,
            "channel": "slack",
            "answer_format": "form",
            "schema": _TIMED_RANGE,
            "wording": {"answer": {"rejected": "Rejected: {reason}"}},
        },
    )
    try:
        modal = await SlackModal.open(stack, fake_slack, await wait_one_send(fake_slack, question))
        for name, value in _EARLY_END.items():
            modal.enter(name, value)
        await modal.submit()
        # The door's time sentence, wrapped by the caller's rejected words, under the END time.
        assert modal.under("end_time") == f":warning: Rejected: {_TIME_ORDER}"
    finally:
        await cancel_and_wait(task)
