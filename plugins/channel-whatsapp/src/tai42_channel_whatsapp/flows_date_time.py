"""A form's date-and-time fields as the two fields WhatsApp can draw, and back.

Meta has a calendar and no clock, so a send that names the time zone of its people draws each
``format: date-time`` field no choice draws as a ``format: date`` field and the ``format: time`` field
of that date. Without a zone no clock time names an instant, so the field stays one text field that
takes the instant with its offset. A send is split before anything of
the Flow is built, so everything kept for it (the pending ask, the sidecars) names the two fields; what
leaves the channel (an answer, the values and the field a reaction reads) names the one field again,
and a reaction's update is split as the send was. The date field carries, under :data:`DATE_TIME_KEY`,
the name of its date-and-time field and the zone its clock time is read in.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from tai42_contract.channels import ChannelDelivery, ChannelInputError, ChannelNotification
from tai42_contract.interactions.models import FieldElement
from tai42_kit.interactions import TIME_OF_KEY, written_date_time, written_time

from tai42_channel_whatsapp.flows_choices import is_choice_field
from tai42_channel_whatsapp.flows_shapes import DATE_TIME_KEY

# The keywords of a date-and-time field its date alone carries.
_DATE_KEYWORDS = ("description", "minDate", "maxDate", "unavailableDates", "rangeStart", "minDays", "maxDays")


class Parts(NamedTuple):
    """The names of the date and the time a date-and-time field is drawn as."""

    date: str
    time: str


def _parts_by_name(properties: dict[str, Any], option_fields: Collection[str]) -> dict[str, Parts]:
    # Each date-and-time field of a schema not split yet, with a free name for each of its two parts.
    used = set(properties)

    def free(base: str) -> str:
        candidate, suffix = base, 2
        while candidate in used:
            candidate, suffix = f"{base}_{suffix}", suffix + 1
        used.add(candidate)
        return candidate

    return {
        name: Parts(free(f"{name}__date"), free(f"{name}__time"))
        for name, prop in properties.items()
        if isinstance(prop, dict)
        and prop.get("type") == "string"
        and prop.get("format") == "date-time"
        and prop.get("control") is None
        and not is_choice_field(name, prop, set(option_fields))
    }


def split_parts(schema: dict[str, Any] | None) -> dict[str, Parts]:
    """The two parts of each date-and-time field of a split ``schema``, by the field's name."""
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return {}
    dates = {
        name: prop[DATE_TIME_KEY]["name"]
        for name, prop in properties.items()
        if isinstance(prop, dict) and DATE_TIME_KEY in prop
    }
    return {
        dates[date]: Parts(date, name)
        for name, prop in properties.items()
        if isinstance(prop, dict) and TIME_OF_KEY in prop and (date := prop[TIME_OF_KEY]) in dates
    }


def _shown_when(name: str, prop: dict[str, Any], parts: dict[str, Parts]) -> dict[str, Any]:
    # A field's ``visibleWhen`` over the split form: a filled date-and-time field is a filled date.
    predicate = prop.get("visibleWhen")
    if not isinstance(predicate, dict) or predicate.get("field") not in parts:
        return {} if predicate is None else {"visibleWhen": predicate}
    if "notEmpty" not in predicate:
        raise ChannelInputError(
            f"form property {name!r}: visibleWhen compares the date-time {predicate['field']!r} with a value; "
            "WhatsApp can only show a field once a date-time is filled (notEmpty)"
        )
    return {"visibleWhen": {**predicate, "field": parts[predicate["field"]].date}}


def split_schema(schema: dict[str, Any], option_fields: Collection[str], time_zone: str) -> dict[str, Any]:
    """``schema`` with each date-and-time field in place as its date and its time, read in ``time_zone``."""
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return schema
    parts = _parts_by_name(properties, option_fields)
    if not parts:
        return schema
    out: dict[str, Any] = {}
    for name, prop in properties.items():
        if not isinstance(prop, dict):
            out[name] = prop
            continue
        shown = _shown_when(name, prop, parts)
        start = prop.get("rangeStart")
        ranged = {"rangeStart": parts[start].date} if isinstance(start, str) and start in parts else {}
        if name not in parts:
            out[name] = {**prop, **shown, **ranged}
            continue
        title = prop.get("title")
        label = title if isinstance(title, str) and title.strip() else name
        out[parts[name].date] = {
            "type": "string",
            "format": "date",
            "title": label,
            **{key: prop[key] for key in _DATE_KEYWORDS if key in prop},
            **shown,
            **ranged,
            DATE_TIME_KEY: {"name": name, "timeZone": time_zone},
        }
        out[parts[name].time] = {
            "type": "string",
            "format": "time",
            "title": label,
            **shown,
            TIME_OF_KEY: parts[name].date,
        }
    split = {**schema, "properties": out}
    if isinstance(schema.get("required"), list):
        split["required"] = _named(schema["required"], parts)
    return split


def _named(names: Collection[str], parts: dict[str, Parts]) -> list[str]:
    return [part for name in names for part in parts.get(name, (name,))]


def with_split_date_times[Send: (ChannelDelivery, ChannelNotification)](send: Send) -> Send:
    """A form ``send`` whose date-and-time fields are each its date and its time, prefills and words included.

    A send that names no time zone is returned as it is.
    """
    if send.schema is None or send.time_zone is None:
        return send
    schema = split_schema(send.schema, send.data.options if send.data is not None else (), send.time_zone)
    parts = split_parts(schema)
    if not parts:
        return send
    update: dict[str, Any] = {"schema": schema}
    if send.data is not None:
        update["data"] = send.data.model_copy(update={"values": split_values(schema, send.data.values)})
    if send.pages is not None:
        update["pages"] = [
            page.model_copy(
                update={
                    "elements": [
                        part
                        for element in page.elements
                        for part in (
                            [FieldElement(kind="field", name=name) for name in parts[element.name]]
                            if isinstance(element, FieldElement) and element.name in parts
                            else [element]
                        )
                    ]
                }
            )
            for page in send.pages
        ]
    if send.wording is not None and send.wording.form is not None:
        fields = {part: words for name, words in send.wording.form.fields.items() for part in parts.get(name, (name,))}
        form = send.wording.form.model_copy(update={"fields": fields})
        update["wording"] = send.wording.model_copy(update={"form": form})
    if isinstance(send, ChannelDelivery) and send.reactions is not None:
        fired_by = _named(send.reactions.field_changed, parts)
        update["reactions"] = send.reactions.model_copy(update={"field_changed": fired_by})
    return send.model_copy(update=update)


def split_values(schema: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    """``values`` of a form over its split ``schema``: each instant as its zone's date and time."""
    parts = split_parts(schema)
    out: dict[str, Any] = {}
    for name, value in values.items():
        if name not in parts:
            out[name] = value
            continue
        date, time = parts[name]
        if value is None or value == "":
            out[date] = out[time] = value
            continue
        zone = schema["properties"][date][DATE_TIME_KEY]["timeZone"]
        try:
            instant = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            # The parser's own error quotes the value.
            raise ChannelInputError(f"form property {name!r}: the value is not a date and time") from None
        clock = instant.astimezone(ZoneInfo(zone))
        out[date] = clock.date().isoformat()
        out[time] = clock.strftime("%H:%M:%S" if clock.second else "%H:%M")
    return out


def joined_values(schema: dict[str, Any] | None, values: dict[str, Any], *, half: bool) -> dict[str, Any]:
    """``values`` over a split ``schema`` with each date and time as the one field's instant in its zone.

    A field with one part filled is, with ``half``, that part alone — a value its format check
    refuses — and else left out, as one with none is.
    """
    out = dict(values)
    if schema is None:
        return out
    for name, (date, time) in split_parts(schema).items():
        day, clock = out.pop(date, None) or "", out.pop(time, None) or ""
        if day and clock:
            zone = schema["properties"][date][DATE_TIME_KEY]["timeZone"]
            out[name] = written_date_time(f"{day}T{written_time(clock)}", zone)
        elif half and (day or clock):
            out[name] = day or clock
    return out


def joined_schema(schema: dict[str, Any] | None) -> dict[str, Any] | None:
    """A split ``schema`` as the reader of an answer takes it: each date-and-time field one field.

    It keeps its title and its ``visibleWhen``, and a ``visibleWhen`` that names its date names it.
    """
    parts = split_parts(schema)
    if schema is None or not parts:
        return schema
    dates = {date: name for name, (date, _) in parts.items()}
    times = {time for _, time in parts.values()}
    joined: dict[str, Any] = {}
    for name, prop in schema["properties"].items():
        if name in times:
            continue
        predicate = prop.get("visibleWhen") if isinstance(prop, dict) else None
        if isinstance(predicate, dict) and predicate.get("field") in dates:
            predicate = {**predicate, "field": dates[predicate["field"]]}
        shown = {} if predicate is None else {"visibleWhen": predicate}
        if name in dates:
            joined[dates[name]] = {"type": "string", "format": "date-time", "title": prop["title"], **shown}
        else:
            joined[name] = {**prop, **shown} if shown else prop
    return {**schema, "properties": joined}


def field_of(schema: dict[str, Any], name: str) -> str:
    """The form's own name of the split ``schema``'s field ``name``."""
    return next((whole for whole, parts in split_parts(schema).items() if name in parts), name)
