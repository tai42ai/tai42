"""How the review page of a WhatsApp Flow form reads a choice field back.

A line of text reads what the field's control holds, the picks' values. The names the person picked by are known to
the data endpoint, to the schema, or only to the list the control drew: :func:`choice_reading` is the one decision
which of them the page reads, and this module holds the screen ``data`` each reading needs.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import Enum
from typing import Any

from tai42_contract.interactions.models import declared_choices

from tai42_channel_whatsapp.flows_choices import chips_single_pick, is_choice_field
from tai42_channel_whatsapp.flows_second_line import shown_name
from tai42_channel_whatsapp.flows_visibility import review_key


class ChoiceReading(Enum):
    """What the review page draws for a choice field."""

    VALUES = "one text of the picks' values, which are also their names"
    ENDPOINT_NAMES = "one text of the picks' names, which the data endpoint writes"
    TEXT_PER_CHOICE = "one text per choice, each holding its name, of which the picked one's shows"
    LIST = "the field's own control again, disabled"


def choice_reading(
    name: str, prop: dict[str, Any], *, endpoint: bool, option_fields: set[str], named_options: set[str]
) -> ChoiceReading:
    """How the review page reads the choice field ``name`` back.

    ``option_fields`` are the fields whose list comes with the send, ``named_options`` those of them whose list
    names a choice otherwise than by its value. A text per choice compares the control's value with each choice's, so
    it reads one pick, held as a text, of choices the schema declares.
    """
    if endpoint:
        return ChoiceReading.ENDPOINT_NAMES
    if name in option_fields:
        return ChoiceReading.LIST if name in named_options else ChoiceReading.VALUES
    if all(shown == value for value, shown in declared_names(prop)):
        return ChoiceReading.VALUES
    if prop.get("type") == "string" and not chips_single_pick(prop):
        return ChoiceReading.TEXT_PER_CHOICE
    return ChoiceReading.LIST


def declared_names(prop: dict[str, Any]) -> list[tuple[str, str]]:
    """The ``(value, shown name)`` of each choice the schema of ``prop`` declares."""
    choices = declared_choices(prop) or []
    return [(choice.value, shown_name(prop, choice.model_dump())) for choice in choices]


def named_option_fields(properties: Mapping[str, Any], options: Mapping[str, list[dict[str, Any]]]) -> set[str]:
    """The fields whose per-send list among ``options`` names a choice otherwise than by its value."""
    return {
        name
        for name, choices in options.items()
        if isinstance(prop := properties.get(name), dict)
        and any(shown_name(prop, choice) != choice["value"] for choice in choices)
    }


def choice_value_key(cname: str, index: int) -> str:
    """The screen-``data`` key of the ``index``-th declared choice's value, which that choice's text compares with."""
    return f"{cname}__choice_{index}"


def review_choice_values(
    pages: Iterable[Mapping[str, Any]],
    properties: Mapping[str, dict[str, Any]],
    names: Mapping[str, str],
    *,
    endpoint: bool,
    option_fields: set[str],
) -> dict[str, str]:
    """The choice values the texts of a review page among ``pages`` compare with, by their screen-``data`` key.

    They ride as ``data``: Meta refuses or never matches some characters in a text written into a condition.
    """
    if not any(page.get("kind") == "review" for page in pages):
        return {}
    return {
        choice_value_key(names[name], index): value
        for name, prop in properties.items()
        if is_choice_field(name, prop, option_fields)
        and choice_reading(name, prop, endpoint=endpoint, option_fields=option_fields, named_options=option_fields)
        is ChoiceReading.TEXT_PER_CHOICE
        for index, (value, _) in enumerate(declared_names(prop))
    }


def picked_carrier(cname: str, properties: Mapping[str, Any]) -> str:
    """The key a review screen's ``data`` carries the names of the picks of the field drawn as ``cname`` under."""
    return review_key(cname, "picked", properties)


def picked_names(value: Any, rows: Iterable[Mapping[str, Any]]) -> str:
    """The names of the picks a choice control's ``value`` holds, as the ``rows`` of its list show them."""
    picks = value if isinstance(value, list) else [value] if value else []
    titles = {row["id"]: row["title"] for row in rows}
    return ", ".join(titles.get(pick, pick) for pick in picks)
