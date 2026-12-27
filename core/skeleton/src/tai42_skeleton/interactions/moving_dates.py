"""The moving dates and closed periods of a form, written as plain dates on the day it is sent.

A form may bound a date by ``today``, ``today+N`` or ``today-N`` and close the days from one date to
another. Every door that sends a form writes those as plain dates before anything else reads the
schema, so what is drawn, stored and later judged is one date; a form judged against its declared
schema alone is read on the day of the judgment.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from tai42_contract.channels import ChannelNotification
from tai42_contract.conversations import AnswerPart
from tai42_kit.interactions import resolve_moving_dates


def with_dates_written(schema: dict[str, Any], time_zone: str | None) -> dict[str, Any]:
    """``schema`` in plain dates, its moving ones counted from the current day of ``time_zone``, UTC's when none."""
    zone = UTC if time_zone is None else ZoneInfo(time_zone)
    return resolve_moving_dates(schema, datetime.now(zone).date())


def message_with_dates_written[Message: (ChannelNotification, AnswerPart)](message: Message) -> Message:
    """A message with the form it carries written in plain dates; one without a form as it is."""
    if message.schema is None:
        return message
    return message.model_copy(update={"schema": with_dates_written(message.schema, message.time_zone)})
