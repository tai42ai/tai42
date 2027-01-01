"""The shape attributes a callback form page's controls carry for its submit script.

Each text, date and number control carries what the page's constant script checks before the
answer leaves the page — the schema ``pattern``, the platform's regex for a typed string
``format``, a range END's start and span, the native number bounds — and, per shape it can
break, the reply it reads as in the page's conversation, with the
caller's ``wording.form.fields[<name>].invalid`` in their place when set. A ``timeOf`` time carries
the date it is the time of, and the END's time its START's time, so the script orders the two times
of a same-date range. A required control carries, beside the native ``required``, the caller's
``wording.form.fields[<name>].required`` sentence, else the route's ``field_required``, when one is
set, which the script shows in place of the browser's own prompt.
"""

from __future__ import annotations

import html
from collections.abc import Mapping
from typing import Any

from tai42_contract.conversations import ResolvedReplyTexts
from tai42_contract.interactions.models import FormShapeKind, shape_reply
from tai42_kit.interactions.form_vocabulary import FORMAT_PATTERNS, TIME_OF_KEY, drawn_number_bounds

from tai42_skeleton.conversations.reply_codes import PLATFORM_REPLY_TEXTS
from tai42_skeleton.interactions.form_schema import paired_time


def attr_value(value: Any) -> str:
    """A double-quoted attribute value, HTML-escaped (quotes included)."""
    return html.escape(str(value), quote=True)


def route_words(texts: ResolvedReplyTexts, code: str) -> bool:
    """Whether the route words the reply ``code`` itself."""
    return texts.template(code).text != PLATFORM_REPLY_TEXTS[code].default


def shape_msg(kind: FormShapeKind, params: dict[str, Any], texts: ResolvedReplyTexts) -> str:
    """One ``data-msg-<kind>`` attribute: the reply a value of that broken shape reads as."""
    reply = shape_reply(kind, params)
    return f' data-msg-{kind.value}="{attr_value(texts.text(reply.code, **reply.tokens))}"'


def invalid_attr(invalid: str | None) -> str:
    """The caller's sentence for any value the field refuses, as ``data-invalid``; empty with none."""
    return f' data-invalid="{attr_value(invalid)}"' if invalid else ""


def shape_attrs(
    prop: dict[str, Any], invalid: str | None, properties: Mapping[str, Any], texts: ResolvedReplyTexts
) -> str:
    """The attributes the submit script checks a control's shapes with, before the answer leaves the page.

    ``data-pattern`` carries the schema ``pattern`` and ``data-format-pattern`` the platform's own
    regex for a typed string ``format`` (``email``/``time``/``date-time``); the script tests each
    with ``new RegExp(...)`` — ECMAScript's unanchored search, JSON Schema's own semantics, never the
    native ``pattern`` attribute (anchored, another regex dialect). A range END carries its START's
    name and its span bounds, and a pair of two ``date-time`` ends marks its END
    ``data-range-instant`` (the instant order is the answer door's). A ``timeOf`` time carries
    ``data-time-of``; the END's time also carries ``data-range-start-time`` (its START's time) and
    the time-order sentence. ``properties`` is the form's properties by name. Each shape the
    control can break carries its reply as ``data-msg-<kind>``, and the caller's
    ``wording.form.fields[<name>].invalid`` rides ``data-invalid``, which the script
    shows in its place. A native bound (``min``/``max``/``minlength``/``maxlength``) is drawn by its control.
    """
    parts = [invalid_attr(invalid)]
    pattern = prop.get("pattern")
    if isinstance(pattern, str):
        parts.append(f' data-pattern="{attr_value(pattern)}"')
        parts.append(shape_msg(FormShapeKind.PATTERN, {"pattern": pattern}, texts))
    form_format = prop.get("format")
    if form_format in ("email", "time", "date-time"):
        parts.append(f' data-format-pattern="{attr_value(FORMAT_PATTERNS[form_format])}"')
        drawn = "datetime-local" if form_format == "date-time" else form_format
        parts.append(shape_msg(FormShapeKind.FORMAT, {"format": drawn}, texts))
    if prop.get("type") in ("integer", "number"):
        parts.append(shape_msg(FormShapeKind.TYPE, {"type": prop["type"]}, texts))
    for key, kind in (
        ("minLength", FormShapeKind.MIN_LENGTH),
        ("maxLength", FormShapeKind.MAX_LENGTH),
        ("minimum", FormShapeKind.MINIMUM),
        ("maximum", FormShapeKind.MAXIMUM),
        ("minDate", FormShapeKind.MIN_DATE),
        ("maxDate", FormShapeKind.MAX_DATE),
    ):
        if key in prop:
            parts.append(shape_msg(kind, {key: prop[key]}, texts))
    if prop.get("unavailableDates"):
        parts.append(shape_msg(FormShapeKind.DATE_UNAVAILABLE, {}, texts))
    parts.append(_range_attrs(prop, properties, texts))
    parts.append(_time_of_attrs(prop, properties, texts))
    return "".join(parts)


def _format_of(properties: Mapping[str, Any], name: str) -> Any:
    prop = properties.get(name)
    return prop.get("format") if isinstance(prop, Mapping) else None


def _range_attrs(prop: dict[str, Any], properties: Mapping[str, Any], texts: ResolvedReplyTexts) -> str:
    # A range END's shape attributes: its START's name, its span bounds and their sentences, and
    # the instant marker of a pair of two ``date-time`` ends.
    start = prop.get("rangeStart")
    if not isinstance(start, str):
        return ""
    span = {key: prop[key] for key in ("minDays", "maxDays") if isinstance(prop.get(key), int)}
    parts = [f' data-range-start="{attr_value(start)}"']
    if prop.get("format") == "date-time" and _format_of(properties, start) == "date-time":
        parts.append(" data-range-instant")
    if "minDays" in span:
        parts.append(f' data-min-days="{span["minDays"]}"')
    if "maxDays" in span:
        parts.append(f' data-max-days="{span["maxDays"]}"')
    parts.append(shape_msg(FormShapeKind.RANGE_ORDER, {"rangeStart": start, "by": "date"}, texts))
    if span:
        parts.append(shape_msg(FormShapeKind.RANGE_SPAN, span, texts))
    return "".join(parts)


def _time_of_attrs(prop: dict[str, Any], properties: Mapping[str, Any], texts: ResolvedReplyTexts) -> str:
    # A ``timeOf`` time's attributes: the date it is the time of; on the END's time also the
    # START's time and the time-order sentence. Empty for any other control.
    date_name = prop.get(TIME_OF_KEY)
    if not isinstance(date_name, str):
        return ""
    parts = [f' data-time-of="{attr_value(date_name)}"']
    date_prop = properties.get(date_name)
    start = date_prop.get("rangeStart") if isinstance(date_prop, Mapping) else None
    start_time = paired_time(start, properties) if isinstance(start, str) else None
    if isinstance(start, str) and start_time is not None:
        parts.append(f' data-range-start-time="{attr_value(start_time)}"')
        parts.append(shape_msg(FormShapeKind.RANGE_ORDER, {"rangeStart": start, "by": "time"}, texts))
    return "".join(parts)


def field_words(field_wording: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """The caller's ``wording.form.fields[<name>]`` entry, or an empty one when the field has none."""
    entry = field_wording.get(name)
    return entry if isinstance(entry, Mapping) else {}


def field_word(words: Mapping[str, Any], member: str) -> str | None:
    """One member of a field's words entry (``invalid``, ``required``, ``length_hint``, ...).

    None when the member is unset.
    """
    value = words.get(member)
    return value if isinstance(value, str) else None


def required_sentence(words: Mapping[str, Any], texts: ResolvedReplyTexts) -> str | None:
    """The sentence set for a missing required value: the caller's for the field, else the route's; else None."""
    own = field_word(words, "required")
    if own is None and route_words(texts, "field_required"):
        return texts.text("field_required")
    return own


def required_attr(is_required: bool, words: Mapping[str, Any], texts: ResolvedReplyTexts) -> str:
    """The native ``required`` attribute of a required control, with its ``data-required`` sentence.

    The ``data-required`` attribute is drawn where a sentence is set (:func:`required_sentence`);
    the submit script shows it in place of the browser's own prompt. An optional control carries
    neither.
    """
    if not is_required:
        return ""
    sentence = required_sentence(words, texts)
    return " required" + (f' data-required="{attr_value(sentence)}"' if sentence is not None else "")


def number_bounds(prop: dict[str, Any]) -> str:
    """The native ``min``/``max`` a number input draws from ``minimum``/``maximum``.

    The browser's ``checkValidity`` enforces them; an exclusive bound is left to the answer door. An
    integer's bounds are whole numbers, since the input steps in whole numbers from its ``min``.
    """
    low, high = drawn_number_bounds(prop)
    attrs = ""
    if low is not None:
        attrs += f' min="{low}"'
    if high is not None:
        attrs += f' max="{high}"'
    return attrs
