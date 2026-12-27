"""Choice classification for the WhatsApp Flow builder.

Which control a choice property renders as: a multiple-choice array of strings, a string with a
schema ``enum`` or per-send options, the radio/dropdown split, and whether a ``control: chips``
choice draws a ``ChipsSelector`` within Meta's 2..20 bound (single- or multi-pick). This module is
the one owner of that classification: the Flow builder modules and the inbound handlers that read a
submitted choice all ask it.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.channels import ChannelInputError
from tai42_contract.interactions import FormControl
from tai42_contract.interactions.models import declared_choices, has_choice_control
from tai42_kit.interactions import RADIO_OPTION_THRESHOLD

# Meta's ``ChipsSelector`` option bounds: it renders at least 2 and at most 20 choices. A
# ``control: chips`` choice whose declared list falls outside this range cannot render as a
# ChipsSelector, so it DEGRADES to the shape's default control (a radio group / dropdown for a
# string, a checkbox group for an array) — a named, documented degrade, never a silent drop.
CHIPS_MIN_CHOICES = 2
CHIPS_MAX_CHOICES = 20

# Meta's ``RadioButtonsGroup`` renders at most 20 choices.
RADIO_MAX_CHOICES = 20


def is_array_of_strings(prop: dict[str, Any]) -> bool:
    """Whether a property is an array whose ``items`` are strings — a multiple-choice field."""
    items = prop.get("items")
    return prop.get("type") == "array" and isinstance(items, dict) and items.get("type") == "string"


def choice_options_enum(prop: dict[str, Any]) -> list[str] | None:
    """The values of the choices a choice property's schema declares, else ``None``."""
    choices = declared_choices(prop)
    return None if choices is None else [choice.value for choice in choices]


def is_choice_field(name: str, prop: dict[str, Any], option_fields: set[str]) -> bool:
    """Whether a property renders as a dynamic CHOICE control (reads a per-send ``data-source``).

    A string that declares a choice list, asks for a choice control or is marked option-bearing by
    the ask, OR an array of strings (multiple choice). Dropdown, RadioButtonsGroup and CheckboxGroup
    all read their options from the per-send ``${data.<field>__ds}`` list.
    """
    if is_array_of_strings(prop):
        return True
    if prop.get("type") != "string":
        return False
    return choice_options_enum(prop) is not None or has_choice_control(prop) or name in option_fields


def choice_component_type(prop: dict[str, Any]) -> str:
    """The Flow control a choice property renders as.

    An array of strings is a ``CheckboxGroup`` (multiple selection). A string choice with a schema
    ``enum`` of at most :data:`RADIO_OPTION_THRESHOLD` options is a ``RadioButtonsGroup`` (the
    short-list control), as is one under ``control: radio``; any other string choice — a longer
    enum, a ``control: dropdown``, or an option-bearing field whose per-send list length is not
    fixed at publish — stays the dynamic ``Dropdown``. Flows has no dropdown that takes several
    choices, so an array marked ``dropdown`` keeps its ``CheckboxGroup``.
    """
    if is_array_of_strings(prop):
        return "CheckboxGroup"
    if prop.get("control") == FormControl.DROPDOWN:
        return "Dropdown"
    enum = choice_options_enum(prop)
    if prop.get("control") == FormControl.RADIO or (enum is not None and len(enum) <= RADIO_OPTION_THRESHOLD):
        return "RadioButtonsGroup"
    return "Dropdown"


def check_radio_count(name: str, prop: dict[str, Any], count: int) -> None:
    """Refuse a ``control: radio`` list past Meta's cap, naming the property and the count."""
    if prop.get("control") == FormControl.RADIO and count > RADIO_MAX_CHOICES:
        raise ChannelInputError(
            f"form schema property {name!r} has control 'radio' with {count} options; WhatsApp draws at most "
            f"{RADIO_MAX_CHOICES} radio buttons"
        )


def draws_boolean_radio(prop: dict[str, Any]) -> bool:
    """Whether a property is a boolean drawn as two radio buttons.

    Its control's value is the text ``true`` or ``false``, ``""`` until one is picked.
    """
    return prop.get("type") == "boolean" and prop.get("control") == FormControl.RADIO


def draws_chips(prop: dict[str, Any]) -> bool:
    """Whether a ``control: chips`` choice property renders as a ``ChipsSelector`` on this channel.

    A ChipsSelector draws Meta's 2..20 choices. A ``chips`` choice whose declared list
    falls outside that range, or that declares none (the length of a list that comes with the send
    is not fixed at publish), DEGRADES to the shape's default control; a property not marked ``chips`` never draws one.
    """
    if prop.get("control") != FormControl.CHIPS:
        return False
    enum = choice_options_enum(prop)
    return enum is not None and CHIPS_MIN_CHOICES <= len(enum) <= CHIPS_MAX_CHOICES


def chips_single_pick(prop: dict[str, Any]) -> bool:
    """Whether a property renders as a SINGLE-pick ``ChipsSelector`` — a ``string`` chips choice.

    Its control value is a one-element LIST (``max-selected-items: 1``), so its screen-``data``
    ``init``/``__val`` carriers are array-typed and the inbound decode unwraps the one-element list
    back to the string. An ARRAY chips choice is already a list answer and needs no unwrap; a chips
    choice that degrades (outside Meta's 2..20) draws a scalar default control and is not this.
    """
    return prop.get("type") == "string" and draws_chips(prop)
