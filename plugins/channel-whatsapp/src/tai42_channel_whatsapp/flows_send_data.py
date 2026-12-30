"""The per-send ``flow_action_payload.data`` a form ask carries.

Each field's prefilled ``init`` value (shaped for its control) and each choice
field's per-send ``data-source`` option list, keyed by the identifier-safe
component name the published Flow uses, each date field's bound values, and the values each
field's condition compares with. A merged ``rangeStart`` pair carries one object ``init`` and the
pair's bounds under its START; a date prefill that is not a ``YYYY-MM-DD`` string, or a per-send
option list on a non-choice property, is refused loudly before any network work.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from tai42_contract.channels import ChannelInputError
from tai42_contract.interactions.models import missing_choice_list
from tai42_kit.interactions import field_choices

from tai42_channel_whatsapp.flows_choices import (
    chips_single_pick,
    draws_boolean_radio,
    is_array_of_strings,
    is_choice_field,
)
from tai42_channel_whatsapp.flows_components import (
    compared_as_held,
    component_names,
    number_keypads,
    number_read_fields,
)
from tai42_channel_whatsapp.flows_dates import (
    date_bound_values,
    floor_carriers,
    floor_ends,
    is_date_field,
    merged_range_bound_values,
    reads_bound_carriers,
    valid_iso_date,
)
from tai42_channel_whatsapp.flows_endpoint import (
    FORM_LINE_MEMBERS,
    error_carriers,
    error_fields,
    form_endpoint_driven,
    form_line_carrier,
    reaction_sets,
    required_fields,
    shaped_fields,
)
from tai42_channel_whatsapp.flows_readback import review_choice_values
from tai42_channel_whatsapp.flows_resolve import form_range_merges, resolve_pages, slot_datanames, slot_start_data
from tai42_channel_whatsapp.flows_second_line import data_source_item, data_source_rows
from tai42_channel_whatsapp.flows_visibility import compared_values


def build_flow_data(
    schema: dict[str, Any],
    values: dict[str, Any] | None,
    options: dict[str, list[dict[str, Any]]] | None,
    pages: list[dict[str, Any]] | None = None,
    field_invalid: dict[str, str] | None = None,
    askless: bool = False,
    field_required: dict[str, str] | None = None,
    form_lines: dict[str, str] | None = None,
    reactions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The ``flow_action_payload.data`` a per-send form carries.

    Every field's ``init`` (its prefilled value, or the empty default) and every choice field's ``ds`` (its
    per-send option list ``{id, title}``, or the schema ``enum`` as the default) — keyed by the field's
    identifier-safe component name (:func:`component_names`), matching the published Flow's data keys.

    A choice field is a string property that carries a schema ``enum`` OR one the send
    marks option-bearing (a key in ``options``), OR an array of strings (a CheckboxGroup) —
    matching the published Flow's dynamic choice controls. A per-send option list keyed on a
    property that is neither a string nor an array of strings cannot be honored and is refused
    loudly, naming the field. A prefill on a ``format: date`` field that is not a valid
    ``YYYY-MM-DD`` string is refused loudly too — that is the only shape Meta's date picker
    accepts — before any network work. An array field's ``init`` is the list of selected
    values (``[]`` when unfilled); a boolean's a bool; a single-pick ``chips`` string's a
    one-element (or empty) list; a merged range START's the object ``{start-date, end-date}``
    of both ends' prefills (a merged END carries no ``init`` of its own); every other field's a
    string. ``pages`` (the same step layout the Flow was built with) decides which ``rangeStart``
    pairs merge, so the data agrees with the published controls. Every field whose control binds an
    ``error-message`` gets an empty ``__err`` (no error shown; a merged range START's is the object
    ``{start-date, end-date}`` of two empty strings); for an ask-less (``askless``)
    endpoint-driven form every shaped field's ``__invalid`` carries the caller's ``field_invalid``
    sentence, every field the shape check can report missing its ``__required`` the caller's
    ``field_required`` sentence, and each form-line carrier the caller's ``form_lines`` line, each else
    the empty string. Every date field whose carriers are read
    (:func:`~tai42_channel_whatsapp.flows_dates.reads_bound_carriers`: a ``CalendarPicker``, or any
    date field of an ask-less endpoint-driven form) carries the values of the bounds its schema declares
    (:func:`~tai42_channel_whatsapp.flows_dates.date_bound_values`; a merged range START the pair's,
    never looser than either end's, refused when they leave no date to pick); a date-range END whose
    picker draws its START's floor carries that floor from the prefilled ``values``
    (:func:`~tai42_channel_whatsapp.flows_dates.floor_carriers`). Every value a drawn field's
    ``visibleWhen`` names (:func:`~tai42_channel_whatsapp.flows_visibility.compared_values`) is carried as written,
    spelled as its controlling field's control holds it
    (:func:`~tai42_channel_whatsapp.flows_components.compared_as_held`; ``reactions``, those the Flow was built
    with, takes part in that), as is every choice value a review page compares with
    (:func:`~tai42_channel_whatsapp.flows_readback.review_choice_values`). Every display slot
    of the form (the entry screen declares them all, as it does every field's carriers) carries
    its start value (:func:`slot_start_data`).
    Raises ``ChannelInputError``.
    """
    values = values or {}
    options = options or {}
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        raise ChannelInputError("form schema must carry a non-empty 'properties' object")
    names = component_names(properties)

    for name in options:
        prop = properties.get(name)
        if not isinstance(prop, dict) or not (prop.get("type") == "string" or is_array_of_strings(prop)):
            raise ChannelInputError(
                f"form field {name!r}: WhatsApp cannot apply per-send options to this property "
                "— only a string or an array of strings maps to a choice control"
            )

    option_fields = set(options)
    resolved_pages, fields_by_screen = resolve_pages(properties, pages, option_fields)
    range_merges = form_range_merges(properties, resolved_pages, fields_by_screen, option_fields)
    merged_ends = set(range_merges)
    merged_starts = {start: end for end, start in range_merges.items()}

    required_raw = schema.get("required")
    required = {str(name) for name in required_raw} if isinstance(required_raw, list) else set()
    # An ask-less endpoint-driven form's data endpoint reads the caller's words and every date
    # field's bound carriers from the request, as the Flow declares them. An ask's send data carries
    # neither.
    reacting = reaction_sets(reactions, properties, option_fields, names)[3]
    endpoint = form_endpoint_driven(
        properties, required, option_fields, names, range_merges, reacting, fields_by_screen
    )
    askless_endpoint = askless and endpoint
    floored = floor_ends(properties, option_fields, range_merges)
    data: dict[str, Any] = {}
    for name, prop in properties.items():
        if name in merged_ends:
            # The merged END carries no ``init``/``ds`` — its START holds the pair's object value.
            continue
        cname = names[name]
        if name in merged_starts:
            data[f"{cname}__init"] = range_init_value(name, merged_starts[name], values)
            data.update(merged_range_bound_values(cname, name, merged_starts[name], properties))
            continue
        data[f"{cname}__init"] = field_init_value(name, prop, values)
        if reads_bound_carriers(name, prop, option_fields, every_screen=askless_endpoint):
            data.update(date_bound_values(cname, prop, floored=name in floored, every_screen=askless_endpoint))
        if isinstance(prop, dict) and is_choice_field(name, prop, option_fields):
            data[f"{cname}__ds"] = _choice_data_source(name, prop, options)
    data.update(
        _shape_carriers(
            properties,
            required,
            option_fields,
            names,
            range_merges,
            _CallerWords(field_invalid or {}, field_required or {}, form_lines or {}) if askless_endpoint else None,
        )
    )
    data.update(floor_carriers(properties, names, option_fields, range_merges, list(properties), values))
    drawn = [name for name in properties if name not in merged_ends]
    number_read = number_read_fields(fields_by_screen[0], number_keypads(properties, option_fields), endpoint=endpoint)
    data.update(compared_data(drawn, properties, names, number_read))
    data.update(review_choice_values(resolved_pages, properties, names, endpoint=endpoint, option_fields=option_fields))
    data.update(slot_start_data(resolved_pages, slot_datanames(resolved_pages)))
    return data


def compared_data(
    fields: Iterable[str], properties: dict[str, Any], names: dict[str, str], number_read: frozenset[str]
) -> dict[str, Any]:
    """The values the conditions of ``fields`` compare with, as a screen's ``data`` holds them.

    ``number_read`` are the screen's :func:`~tai42_channel_whatsapp.flows_components.number_read_fields`.
    """
    return {
        key: compared_as_held(named.value, properties[named.controller], named.controller in number_read)
        for key, named in compared_values(fields, properties, names).items()
    }


def _shape_carriers(
    properties: dict[str, Any],
    required: set[str],
    option_fields: set[str],
    names: dict[str, str],
    range_merges: dict[str, str],
    words: _CallerWords | None,
) -> dict[str, Any]:
    # The per-send shape carriers: an empty ``__err`` for every control binding an error-message (a
    # merged range's the empty ``{start-date, end-date}`` object), and (an ask-less endpoint-driven
    # form, ``words`` given) each shaped field's ``__invalid`` sentence, each reportable-missing
    # field's ``__required`` sentence and each form-line carrier's line, empty when unset.
    bound = error_fields(properties, required, option_fields, names, set(range_merges))
    carriers = error_carriers(properties, names, bound, range_merges, {})
    if words is not None:
        for name in shaped_fields(properties):
            carriers[f"{names[name]}__invalid"] = words.invalid.get(name, "")
        for name in required_fields(properties, required):
            carriers[f"{names[name]}__required"] = words.required.get(name, "")
        for member in FORM_LINE_MEMBERS:
            carriers[form_line_carrier(member)] = words.lines.get(member, "")
    return carriers


@dataclass(frozen=True)
class _CallerWords:
    # The caller's words an ask-less endpoint-driven form carries as screen data: the per-field
    # ``invalid`` and ``required`` sentences and the form-level lines, by property name / member.
    invalid: dict[str, str]
    required: dict[str, str]
    lines: dict[str, str]


def field_init_value(name: str, prop: dict[str, Any], values: dict[str, Any]) -> Any:
    """A non-range field's ``init`` value for the per-send data model.

    The prefilled value shaped for its control (:func:`_control_value`), or — the field absent from
    ``values`` or ``None`` there (a cleared field) — the control's empty default (``[]`` for an array
    or a single-pick chips, ``False`` for an opt-in, ``""`` otherwise). A ``format: date`` prefill that is not a
    ``YYYY-MM-DD`` string is refused loudly — the only shape Meta's date picker accepts.
    """
    prop_type = prop.get("type") if isinstance(prop, dict) else None
    raw = values.get(name)
    if raw is not None:
        if is_date_field(prop) and not (isinstance(raw, str) and valid_iso_date(raw)):
            raise ChannelInputError(
                f"form property {name!r}: a date field prefill must be a 'YYYY-MM-DD' string "
                f"(the shape Meta's date picker sets and returns), got {raw!r}"
            )
        return _control_value(prop, raw)
    if chips_single_pick(prop):
        return []
    if draws_boolean_radio(prop):
        return ""
    return [] if prop_type == "array" else False if prop_type == "boolean" else ""


def range_init_value(start: str, end: str, values: dict[str, Any]) -> dict[str, str]:
    """The merged range control's ``init`` — the object of both ends' date prefills (empty strings when unfilled).

    Each end's prefill, when present, must already be a ``YYYY-MM-DD`` string (every date field's
    prefill is proven so by its own date check); an absent or ``None`` prefill is the empty string
    Meta's range control reads as unset.
    """

    def _date_member(name: str) -> str:
        raw = values.get(name)
        if raw is None:
            return ""
        if not (isinstance(raw, str) and valid_iso_date(raw)):
            raise ChannelInputError(
                f"form property {name!r}: a date field prefill must be a 'YYYY-MM-DD' string "
                f"(the shape Meta's date picker sets and returns), got {raw!r}"
            )
        return raw

    return {"start-date": _date_member(start), "end-date": _date_member(end)}


def _control_value(prop: dict[str, Any], raw: Any) -> Any:
    """A field's value as its control holds it.

    A list for an array (CheckboxGroup), a one-element list for a single-pick ``chips`` string, a bool
    for an OptIn, the text ``true`` or ``false`` for a boolean drawn as two radio buttons, else a string.
    """
    if chips_single_pick(prop):
        return [raw if isinstance(raw, str) else str(raw)]
    if draws_boolean_radio(prop):
        return str(bool(raw)).lower()
    prop_type = prop.get("type")
    if prop_type == "boolean":
        return bool(raw)
    if prop_type == "array":
        return raw if isinstance(raw, list) else [str(raw)]
    return raw if isinstance(raw, str) else str(raw)


def _choice_data_source(
    name: str, prop: dict[str, Any], options: dict[str, list[dict[str, Any]]]
) -> list[dict[str, str]]:
    """A choice field's per-send ``data-source`` — the explicit per-send option list, else the declared one.

    Raises ``ChannelInputError`` when neither is available (a choice control with no options to show).
    """
    if name in options:
        return data_source_rows(name, prop, options[name])
    declared = field_choices(prop, None)
    if declared is None:
        raise ChannelInputError(missing_choice_list(name, prop))
    return [data_source_item(name, prop, choice) for choice in declared]
