"""The views of a form's modal that hold no field: its review page, and the lines that end it.

The review page stands in place of the fields once they are submitted: its display blocks, a readback of the
values, and a button back to the fields. The waiting, sent and unavailable views each hold one line and
submit nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_kit.interactions import choice_name, field_choices

from tai42_channel_slack.blocks import authored_mrkdwn
from tai42_channel_slack.correlation import QuestionRecord, ViewRecord
from tai42_channel_slack.form_blocks import (
    field_boolean_words,
    field_instant,
    form_properties,
    form_sections,
    slack_instant,
)
from tai42_channel_slack.forms import (
    BACK_ACTION_ID,
    button_text,
    carried,
    display_blocks,
    modal_view,
    page_header,
    shown_fields,
    wording_chapter,
)

__all__ = ["UNAVAILABLE_LINE", "review_page", "review_view", "sent_view", "unavailable_view", "waiting_view"]

#: The line that tells a person a question is over, where the caller set none.
UNAVAILABLE_LINE = "This question is no longer available."
_REVIEW_EMPTY_LINE = "No answers to review yet."
_BACK_LABEL = "Back"
_WAITING_LINE = "Sending your answer…"
_SENT_LINE = "Your answer was sent."


def review_page(question: QuestionRecord) -> dict[str, Any] | None:
    """The form's review page, or ``None`` for a form that submits from its fields."""
    return next((page for page in question.pages or [] if page.get("kind") == "review"), None)


def _readback_value(question: QuestionRecord, view: ViewRecord, name: str) -> str:
    # A bool reads in its field's words, a date and time as the moment in the reader's own zone, a pick by its
    # choice's name (a list's comma-joined), any other value as its text.
    spec, value = form_properties(question.schema)[name], view.values[name]
    if isinstance(value, bool):
        yes, no = field_boolean_words((wording_chapter(question, "form").get("fields") or {}).get(name))
        return authored_mrkdwn(yes if value else no)
    if spec.get("format") == "date-time":
        return slack_instant(field_instant(name, value), view.time_zone)
    choices = field_choices(spec, view.options.get(name)) or []
    picks = value if isinstance(value, list) else [value]
    return authored_mrkdwn(", ".join(choice_name(choices, pick) for pick in picks))


def _readback(question: QuestionRecord, view: ViewRecord) -> str:
    properties = form_properties(question.schema)
    lines = [
        f"*{authored_mrkdwn(str(properties[name].get('title') or name))}*: {_readback_value(question, view, name)}"
        for name in shown_fields(question, view.values)
        if view.values.get(name) not in (None, [])
    ]
    if lines:
        return "\n".join(lines)
    return authored_mrkdwn(wording_chapter(question, "form").get("review_empty") or _REVIEW_EMPTY_LINE)


def _back_button(question: QuestionRecord) -> dict[str, Any]:
    label = wording_chapter(question, "form").get("back") or _BACK_LABEL
    return {"type": "button", "action_id": BACK_ACTION_ID, "text": button_text("back", label)}


def review_view(question: QuestionRecord, view: ViewRecord) -> dict[str, Any]:
    """The review page: its title and display blocks, one line per shown field with a value, the Back button.

    Raises :class:`~tai42_channel_slack.form_blocks.FormSchemaError` on a part Slack cannot draw.
    """
    page = review_page(question)
    if page is None:
        raise ValueError(f"form question {question.interaction_id} has no review page")
    blocks = [page_header(str(page["title"]))]
    for element in page["elements"]:
        blocks += display_blocks(element, view.display)
    blocks += form_sections(_readback(question, view))
    blocks.append({"type": "actions", "elements": [_back_button(question)]})
    return modal_view(question, blocks, submits=True)


def waiting_view(question: QuestionRecord) -> dict[str, Any]:
    """The view a person sees while their submitted answer is worked on, in the caller's ``status.sending`` words."""
    line = wording_chapter(question, "status").get("sending") or _WAITING_LINE
    return modal_view(question, form_sections(authored_mrkdwn(line)), submits=False)


def sent_view(question: QuestionRecord) -> dict[str, Any]:
    """The view that tells a person their answer was sent."""
    return modal_view(question, form_sections(_SENT_LINE), submits=False)


def unavailable_view(payload_view: Mapping[str, Any]) -> dict[str, Any]:
    """The view that tells a person the question is over.

    Its title, close word and line are read from the view the payload carries, which outlives the records.
    """
    _interaction_id, line = carried(payload_view["private_metadata"])
    return {
        "type": "modal",
        "title": payload_view["title"],
        "close": payload_view["close"],
        "blocks": form_sections(authored_mrkdwn(line or UNAVAILABLE_LINE)),
    }
