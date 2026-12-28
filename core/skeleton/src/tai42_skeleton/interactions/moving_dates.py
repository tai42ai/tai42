"""The dates and times of a form as it is sent: moving dates as plain dates, times in their one spelling.

A form may bound a date by ``today``, ``today+N`` or ``today-N`` and close the days from one date to
another. Every door that sends a form writes those as plain dates before anything else reads the
schema, so what is drawn, stored and later judged is one date; a form judged against its declared
schema alone is read on the day of the judgment. The form's own times, such as the choices of a time
field, are written at the same doors, as an answer's are.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from tai42_contract.channels import ChannelNotification
from tai42_contract.conversations import AnswerPart
from tai42_contract.interactions import FormData
from tai42_kit.interactions import (
    form_with_times_written,
    options_with_times_written,
    resolve_moving_dates,
    with_times_written,
)


def with_dates_written(schema: dict[str, Any], time_zone: str | None) -> dict[str, Any]:
    """``schema`` in plain dates and written times, both read in ``time_zone``.

    With no ``time_zone`` a moving date is counted from UTC's current day.
    """
    zone = UTC if time_zone is None else ZoneInfo(time_zone)
    return form_with_times_written(resolve_moving_dates(schema, datetime.now(zone).date()), time_zone)


def data_with_times_written(schema: dict[str, Any], data: FormData, time_zone: str | None) -> FormData:
    """``data`` with the times it prefills and the choices of a time it lists written."""
    options = {name: [option.model_dump(exclude_none=True) for option in sent] for name, sent in data.options.items()}
    written = {
        "values": with_times_written(schema, data.values, time_zone),
        "options": options_with_times_written(schema, options, time_zone),
    }
    return FormData.model_validate(written)


def message_with_dates_written[Message: (ChannelNotification, AnswerPart)](message: Message) -> Message:
    """A message with its form, and the data sent beside it, in written dates and times; one without a form as it is."""
    if message.schema is None:
        return message
    data = None if message.data is None else data_with_times_written(message.schema, message.data, message.time_zone)
    return message.model_copy(update={"schema": with_dates_written(message.schema, message.time_zone), "data": data})
