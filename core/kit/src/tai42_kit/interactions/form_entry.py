"""A form's values as they enter a conversation: the structured copy and the text that reads it."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple

from tai42_kit.interactions.form_times import form_with_times_written, with_times_written
from tai42_kit.interactions.form_vocabulary import hidden_fields
from tai42_kit.utils.data.form_text import render_form_text


class EnteredForm(NamedTuple):
    """A submitted form's values and their ``label: value`` text, both with one spelling of each time."""

    form: dict[str, Any]
    text: str


def entered_form(values: Mapping[str, Any], schema: dict[str, Any] | None, time_zone: str | None) -> EnteredForm:
    """The submitted ``values`` of a form that is no answer to a pending question.

    Each time is in the spelling an answer's has
    (:func:`~tai42_kit.interactions.form_times.with_times_written`): ``schema`` names the time
    fields and the labels, ``time_zone`` the zone of a clock time without an offset. A field the
    values hide (:func:`~tai42_kit.interactions.form_vocabulary.hidden_fields`) is left out, the
    times a condition compares written as the values' are. The values are not judged; with no
    ``schema`` they stay as they came.
    """
    written = with_times_written(schema, values, time_zone)
    properties = None if schema is None else form_with_times_written(schema, time_zone).get("properties")
    hidden = hidden_fields(properties, written) if isinstance(properties, dict) else set()
    form = {name: value for name, value in written.items() if name not in hidden}
    return EnteredForm(form, render_form_text(form, schema))
