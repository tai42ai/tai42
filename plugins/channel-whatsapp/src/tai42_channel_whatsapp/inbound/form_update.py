"""A reaction's FORM UPDATE as an endpoint-driven WhatsApp form takes it.

The update is first read over the fields the Flow draws and the picks the request carries, then written as the
``data`` keys of the screen an answer shows.
"""

from __future__ import annotations

from typing import Any

from tai42_kit.interactions import display_slot_text, offered_picks

from tai42_channel_whatsapp.endpoint_form_sidecar import EndpointForm
from tai42_channel_whatsapp.flow_pictures import embed_display_pictures
from tai42_channel_whatsapp.flow_token import FlowToken
from tai42_channel_whatsapp.flows_components import component_names, payload_labels
from tai42_channel_whatsapp.flows_date_time import split_parts, split_values
from tai42_channel_whatsapp.flows_readback import picked_carrier, picked_names
from tai42_channel_whatsapp.flows_resolve import pages_without_picture_content, slot_datanames, slot_start_data
from tai42_channel_whatsapp.flows_screen_data import review_choices
from tai42_channel_whatsapp.flows_second_line import data_source_rows
from tai42_channel_whatsapp.flows_send_data import field_init_value, range_init_value
from tai42_channel_whatsapp.inbound.form_geometry import form_geometry, screen_fields
from tai42_channel_whatsapp.inbound.form_lines import form_texts, refused_line
from tai42_channel_whatsapp.inbound.forms import coerce_value
from tai42_channel_whatsapp.inbound.step_values import carried_value, range_pair_values, shown_carriers


def drawn_update(update: dict[str, Any], form: EndpointForm) -> dict[str, Any]:
    """A reaction's ``update`` over the fields the Flow draws: a date and time's value split, its error on its date."""
    parts = split_parts(form.schema)
    out = dict(update)
    if update.get("values"):
        out["values"] = split_values(form.schema, update["values"])
    if update.get("errors"):
        out["errors"] = {parts.get(name, (name,))[0]: message for name, message in update["errors"].items()}
    return out


def with_dropped_picks(update: dict[str, Any], form: EndpointForm, data: dict[str, Any]) -> dict[str, Any]:
    """``update`` with each held pick its new choice lists no longer offer dropped before its own values.

    A field the update gives a new list holds the pick the request carried for it
    (:func:`~tai42_channel_whatsapp.inbound.step_values.carried_value`), read as its schema type. What the new
    list no longer offers (:func:`~tai42_kit.interactions.offered_picks`) becomes a value of the
    update: a single pick ``None`` (cleared), a multiple pick the entries the list still offers. The
    update's own values are laid over those, never filtered.
    """
    options = update.get("options") or {}
    if not options:
        return update
    properties = form.schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    names = component_names(properties)
    held: dict[str, Any] = {}
    for name in options:
        prop = properties.get(name)
        if not isinstance(prop, dict):
            continue
        value = coerce_value(carried_value(name, data, names), prop)
        if value not in (None, "", []):
            held[name] = value
    kept = offered_picks(held, options)
    dropped = {name: kept.get(name) for name, value in held.items() if kept.get(name) != value}
    if not dropped:
        return update
    return {**update, "values": {**dropped, **(update.get("values") or {})}}


def _updated_values(update: dict[str, Any], form: EndpointForm, data: dict[str, Any]) -> dict[str, Any]:
    # Each field value a FORM UPDATE sets, as the field's control holds it, a merged range's pair under its START.
    properties, _, _, range_merges = form_geometry(form)
    names = component_names(properties)
    update_values = update.get("values") or {}
    held: dict[str, Any] = {}
    for end, start in range_merges.items():
        if start in update_values or end in update_values:
            pair = range_pair_values(start, end, properties, data, update_values, names)
            held[start] = range_init_value(start, end, pair)
    for name in update_values:
        if name in range_merges or name in range_merges.values():
            continue
        prop = properties.get(name)
        held[name] = field_init_value(name, prop if isinstance(prop, dict) else {}, update_values)
    return held


async def update_data(
    update: dict[str, Any], form: EndpointForm, data: dict[str, Any], screen: str, token: FlowToken
) -> dict[str, Any]:
    """The keys a FORM UPDATE sets in the ``data`` of ``screen``, the one the answer shows.

    They are the carriers of its field values, its option lists, display slots and error message, and what a
    review ``screen`` reads back of the values the update leaves (:func:`_read_back`).
    A field value is shaped for its control by the one shaper the send uses (a ``None`` value is the
    control's empty default) and set as the field's ``__init`` and, for a field of another screen, as the
    ``__val`` the later screens and the submit read; a member of a merged range pair re-shapes the START's
    pair object over the pair the request carried, and the END writes nothing of its own. A display value on an
    image slot that is a link is fetched, and one that is a stored-media reference is read, and embedded
    (:func:`embed_display_pictures`). A slot's data is a string: a ``None`` value leaves the slot
    unfilled (a text block's own text, or empty; an image's empty source, so its alt text shows),
    and a number or boolean is written as the web widget writes it
    (:func:`~tai42_kit.interactions.display_slot_text`). The error message of an update carrying
    field errors is the refusal line of the conversation ``token`` names, listing them (:func:`refused_line`).
    """
    properties, _, _, _ = form_geometry(form)
    names = component_names(properties)
    labels = payload_labels(properties)
    slots = slot_datanames(form.pages)
    held = _updated_values(update, form, data)
    fields_by_screen, current = screen_fields(form, screen)
    this_fields = fields_by_screen[current] if current is not None else []
    out: dict[str, Any] = {}
    for name, value in held.items():
        out[f"{names[name]}__init"] = value
        if name not in this_fields:
            out[f"{names[name]}__val"] = value
    for name, option_list in (update.get("options") or {}).items():
        prop = properties.get(name)
        prop = prop if isinstance(prop, dict) else {}
        out[f"{names[name]}__ds"] = data_source_rows(name, prop, option_list)
    unfilled = slot_start_data(pages_without_picture_content(form.pages) or [], slots)
    for slot, value in (await embed_display_pictures(update.get("display"), form.pages) or {}).items():
        if slot in slots:
            key = slots[slot]
            out[key] = unfilled[key] if value is None else display_slot_text(value)
    errors = update.get("errors") or {}
    if errors:
        out["error_message"] = refused_line(
            await form_texts(token),
            [(labels.get(str(field), str(field)), str(message)) for field, message in errors.items()],
        )
    out.update(_read_back(form, screen, {**data, **out, **held}))
    return out


def _read_back(form: EndpointForm, screen: str, data: dict[str, Any]) -> dict[str, Any]:
    """What a review ``screen`` reads of the earlier fields beside their values; nothing for any other screen.

    Whether each per-case field was shown (:func:`shown_carriers`) and the names of each choice field's picks
    (:func:`~tai42_channel_whatsapp.flows_readback.picked_names`), for the values ``data`` holds by schema name
    and the lists it holds by carrier.
    """
    properties, resolved, fields_by_screen, _ = form_geometry(form)
    _, current = screen_fields(form, screen)
    if current is None or resolved[current].get("kind") != "review":
        return {}
    names = component_names(properties)
    earlier = fields_by_screen[:current]
    out: dict[str, Any] = dict(shown_carriers(properties, names, earlier, data))
    collected = [field for group in earlier for field in group]
    for name in review_choices(collected, resolved[current:], properties, set(form.option_fields)):
        out[picked_carrier(names[name], properties)] = picked_names(data.get(name), data[f"{names[name]}__ds"])
    return out
