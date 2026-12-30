"""A form's moving dates are written as plain dates on the day the form is sent, at every door that sends one."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import Any

import pytest
from tai42_contract.channels import ChannelNotification
from tai42_contract.conversations import AnswerPart
from tai42_contract.interactions import AnswerFormat, QuestionFormat
from tests._fakes.addressing_channels import NotifyRecordingChannel

from tai42_skeleton.channels.notify import notify_user
from tai42_skeleton.interactions import moving_dates
from tai42_skeleton.interactions.ask.validate import validate_ask_arguments
from tai42_skeleton.interactions.form_shapes import form_shape_errors


class _LateEvening(datetime):
    """The last evening of March in UTC, already the first of April in the zones to its east."""

    @classmethod
    def now(cls, tz=None):
        return datetime.fromisoformat("2026-03-31T22:30:00+00:00").astimezone(tz)


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(moving_dates, "datetime", _LateEvening)


def _schema(**bounds: Any) -> dict[str, Any]:
    return {"type": "object", "properties": {"on": {"type": "string", "format": "date", **bounds}}}


_MOVING = _schema(minDate="today", maxDate="today+30")
_IN_UTC = _schema(minDate="2026-03-31", maxDate="2026-04-30")
_IN_JERUSALEM = _schema(minDate="2026-04-01", maxDate="2026-05-01")


class _FormChannel(NotifyRecordingChannel):
    supports_form_notifications = True
    supports_form_delivery = True

    def __init__(self) -> None:
        super().__init__()
        self.checked: list[dict[str, Any]] = []

    def validate_form_schema(self, schema: dict[str, Any], question: str, option_fields: Collection[str]) -> None:
        self.checked.append(schema)


async def _asked(schema: dict[str, Any], **extra: Any) -> Any:
    arguments: dict[str, Any] = {
        "answer_format": "form",
        "options": None,
        "data": None,
        "pages": None,
        "timeout": 5,
        "link": None,
        "verifier": None,
        "channel": None,
        "recipient": None,
        "audience": None,
        "mode": "sync",
        "expiry_at": None,
        "to": "user",
        "payload": None,
    }
    return (await validate_ask_arguments("q", schema=schema, **{**arguments, **extra})).schema


async def test_an_ask_carries_the_dates_of_the_day_it_is_asked(register_channel) -> None:
    channel = _FormChannel()
    register_channel("forms", channel)
    assert await _asked(_MOVING) == _IN_UTC
    assert await _asked(_MOVING, channel="forms") == _IN_UTC
    assert channel.checked == [_IN_UTC]


async def test_an_ask_carries_the_dates_of_its_zone() -> None:
    assert await _asked(_MOVING, time_zone="Asia/Jerusalem") == _IN_JERUSALEM


async def test_an_ask_whose_dates_cross_on_its_day_is_refused() -> None:
    with pytest.raises(ValueError, match="'on' has maxDate '2026-04-01' before minDate '2026-04-02'"):
        await _asked(_schema(minDate="today+2", maxDate="2026-04-01"))


async def test_an_ask_judges_a_prefilled_date_by_the_dates_of_its_day() -> None:
    await _asked(_MOVING, data={"values": {"on": "2026-04-30"}})
    with pytest.raises(ValueError, match="form data value for 'on' is refused by its schema"):
        await _asked(_MOVING, data={"values": {"on": "2026-05-01"}})


async def test_a_notification_carries_the_dates_of_its_zone(register_channel, sink_redis) -> None:
    channel = _FormChannel()
    register_channel("forms", channel)
    await notify_user(ChannelNotification(message="When?", schema=_MOVING, time_zone="Asia/Jerusalem"), channel="forms")
    assert [sent.schema for sent in channel.notifications] == [_IN_JERUSALEM]
    assert channel.checked == [_IN_JERUSALEM]


def test_a_part_carries_the_dates_of_its_zone() -> None:
    part = AnswerPart(message="When?", schema=_MOVING, time_zone="Asia/Jerusalem")
    assert moving_dates.message_with_dates_written(part) == part.model_copy(update={"schema": _IN_JERUSALEM})
    plain = AnswerPart(message="Hello")
    assert moving_dates.message_with_dates_written(plain) is plain


def test_a_form_judged_by_its_declared_schema_is_read_on_the_day_of_the_judgment() -> None:
    question = QuestionFormat(answer_format=AnswerFormat.FORM, format_payload={"schema": _MOVING})
    in_zone = question.model_copy(update={"time_zone": "Asia/Jerusalem"})
    assert form_shape_errors(question, {"on": "2026-03-31"}) == []
    assert [error.field for error in form_shape_errors(in_zone, {"on": "2026-03-31"})] == ["on"]


_CLOSED = _schema(unavailableDates=[{"from": "2026-07-01", "to": "2026-07-03"}, "sunday"])
_CLOSED_DAYS = _schema(unavailableDates=["2026-07-01", "2026-07-02", "2026-07-03", "sunday"])


async def test_a_closed_period_leaves_every_door_as_its_days(register_channel, sink_redis) -> None:
    channel = _FormChannel()
    register_channel("forms", channel)
    assert await _asked(_CLOSED) == _CLOSED_DAYS
    assert await _asked(_CLOSED, channel="forms") == _CLOSED_DAYS
    await notify_user(ChannelNotification(message="When?", schema=_CLOSED), channel="forms")
    assert [sent.schema for sent in channel.notifications] == [_CLOSED_DAYS]
    part = moving_dates.message_with_dates_written(AnswerPart(message="When?", schema=_CLOSED))
    assert part.schema == _CLOSED_DAYS


async def test_an_ask_with_a_period_that_ends_before_it_starts_is_refused() -> None:
    with pytest.raises(ValueError, match="'on' has an unavailableDates entry with to '2026-07-01' before from"):
        await _asked(_schema(unavailableDates=[{"from": "2026-07-15", "to": "2026-07-01"}]))


def test_both_ends_of_a_closed_period_and_the_days_between_are_refused() -> None:
    question = QuestionFormat(answer_format=AnswerFormat.FORM, format_payload={"schema": _CLOSED})
    refused = [day for day in range(1, 5) if form_shape_errors(question, {"on": f"2026-07-0{day}"})]
    assert form_shape_errors(question, {"on": "2026-06-30"}) == []
    assert refused == [1, 2, 3]
