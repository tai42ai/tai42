"""A date-and-time field as its date and its time, over a form's send and what comes back of it."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.channels import ChannelInputError, ChannelNotification
from tai42_contract.interactions.models import FieldWording, FormReactions, FormWording, Wording

from tai42_channel_whatsapp import WhatsAppChannel
from tai42_channel_whatsapp.flows import build_form_flow
from tai42_channel_whatsapp.flows_date_time import (
    field_of,
    joined_schema,
    joined_values,
    split_schema,
    split_values,
    with_split_date_times,
)
from tai42_channel_whatsapp.flows_send_data import build_flow_data

from .conftest import form_delivery

_ZONE = "Asia/Jerusalem"
_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "note": {"type": "string"},
        "start": {
            "type": "string",
            "format": "date-time",
            "title": "From",
            "description": "When it begins",
            "minDate": "2026-07-01",
        },
        "end": {"type": "string", "format": "date-time", "rangeStart": "start", "maxDays": 3},
        "why": {"type": "string", "visibleWhen": {"field": "start", "notEmpty": True}},
    },
    "required": ["start"],
}


def _split(schema: dict[str, Any] = _SCHEMA) -> dict[str, Any]:
    return split_schema(schema, (), _ZONE)


def test_a_date_and_time_is_a_date_and_the_time_of_that_date_in_its_place() -> None:
    split = _split()
    assert list(split["properties"]) == ["note", "start__date", "start__time", "end__date", "end__time", "why"]
    assert split["properties"]["start__date"] == {
        "type": "string",
        "format": "date",
        "title": "From",
        "description": "When it begins",
        "minDate": "2026-07-01",
        "dateTime": {"name": "start", "timeZone": _ZONE},
    }
    assert split["properties"]["start__time"] == {
        "type": "string",
        "format": "time",
        "title": "From",
        "timeOf": "start__date",
    }
    assert split["properties"]["end__date"]["rangeStart"] == "start__date"
    assert split["properties"]["end__date"]["maxDays"] == 3
    assert split["properties"]["end__date"]["title"] == "end"
    assert split["properties"]["why"]["visibleWhen"] == {"field": "start__date", "notEmpty": True}
    assert split["required"] == ["start__date", "start__time"]


def test_a_review_line_of_the_time_reads_the_fields_own_label() -> None:
    pages = [
        {"title": "When", "kind": "input", "elements": [{"kind": "field", "name": n} for n in _split()["properties"]]},
        {"title": "Look", "kind": "review", "elements": []},
    ]
    flow, _ = build_form_flow(_split(), pages)
    lines = [child["text"] for child in flow["screens"][1]["layout"]["children"] if child["type"] == "TextBody"]
    assert "`'From: ' ${data.start__date__val}`" in lines
    assert "`'From: ' ${data.start__time__val}`" in lines


def test_a_split_form_draws_calendars_and_times() -> None:
    flow, _ = build_form_flow(_split())
    drawn = str(flow)
    assert "CalendarPicker" in drawn
    assert "09:30" in drawn


def test_a_part_takes_a_name_no_field_has() -> None:
    schema = {
        "type": "object",
        "properties": {"at": {"type": "string", "format": "date-time"}, "at__date": {"type": "string"}},
    }
    assert list(_split(schema)["properties"]) == ["at__date_2", "at__time", "at__date"]


@pytest.mark.parametrize(
    "prop", [{"enum": ["2026-07-01T09:00:00Z"]}, {"control": "textarea"}, {"format": "date"}, {"format": "time"}]
)
def test_any_other_field_stays_as_it_is(prop: dict[str, Any]) -> None:
    schema = {"type": "object", "properties": {"at": {"type": "string", "format": "date-time", **prop}}}
    assert _split(schema) is schema


def test_a_field_shown_for_one_date_and_time_is_refused_naming_it() -> None:
    schema = {
        "type": "object",
        "properties": {
            "at": {"type": "string", "format": "date-time"},
            "why": {"type": "string", "visibleWhen": {"field": "at", "equals": "2026-07-01T09:00:00Z"}},
        },
    }
    with pytest.raises(ChannelInputError, match="'why'"):
        _split(schema)


def test_an_instant_is_drawn_as_its_zones_date_and_time_and_comes_back() -> None:
    split = _split()
    values = {"note": "x", "start": "2026-07-01T22:30:00Z", "end": None}
    drawn = split_values(split, values)
    assert drawn == {
        "note": "x",
        "start__date": "2026-07-02",
        "start__time": "01:30",
        "end__date": None,
        "end__time": None,
    }
    assert joined_values(split, drawn, half=False) == {"note": "x", "start": "2026-07-02T01:30:00+03:00"}


def test_a_one_digit_hour_joins_as_two() -> None:
    drawn = {"start__date": "2026-07-02", "start__time": "9:30"}
    assert joined_values(_split(), drawn, half=False) == {"start": "2026-07-02T09:30:00+03:00"}


@pytest.mark.parametrize("filled", [{"start__date": "2026-07-02"}, {"start__time": "09:30"}])
def test_one_filled_part_alone_is_left_out_or_handed_on_as_it_is(filled: dict[str, Any]) -> None:
    (value,) = filled.values()
    assert joined_values(_split(), filled, half=False) == {}
    assert joined_values(_split(), filled, half=True) == {"start": value}


def test_the_readers_schema_holds_the_one_field_under_its_title() -> None:
    joined = joined_schema(_split())
    assert joined is not None
    assert list(joined["properties"]) == ["note", "start", "end", "why"]
    assert joined["properties"]["start"]["title"] == "From"
    assert field_of(_split(), "start__time") == "start"
    assert field_of(_split(), "note") == "note"


def test_a_send_is_split_with_its_prefills_words_pages_and_triggers() -> None:
    delivery = form_delivery(
        _SCHEMA,
        time_zone=_ZONE,
        data={"values": {"start": "2026-07-01T09:30:00+03:00"}, "options": {}},
        pages=[
            {"title": "One", "elements": [{"kind": "field", "name": name} for name in ("start", "end")]},
            {"title": "Two", "elements": [{"kind": "field", "name": name} for name in ("note", "why")]},
        ],
        wording=Wording(form=FormWording(fields={"start": FieldWording(invalid="Pick a time")})),
        reactions=FormReactions(field_changed=["start"]),
    )
    split = with_split_date_times(delivery)
    assert split.data.values == {"start__date": "2026-07-01", "start__time": "09:30"}
    assert [element.name for element in split.pages[0].elements] == [
        "start__date",
        "start__time",
        "end__date",
        "end__time",
    ]
    assert set(split.wording.form.fields) == {"start__date", "start__time"}
    assert split.reactions.field_changed == ["start__date", "start__time"]
    assert "start" in delivery.schema["properties"]


def test_a_send_without_a_zone_stays_as_it_is() -> None:
    delivery = form_delivery(_SCHEMA)
    assert with_split_date_times(delivery) is delivery


def test_a_form_sent_without_a_zone_shows_a_field_for_the_date_and_time_typed_as_it_compares() -> None:
    at = "2026-07-01T09:30:00Z"
    schema = {
        "type": "object",
        "properties": {
            "at": {"type": "string", "format": "date-time"},
            "why": {"type": "string", "visibleWhen": {"field": "at", "equals": at}},
        },
    }
    WhatsAppChannel().validate_form_schema(schema, "When?", ())
    sent = with_split_date_times(ChannelNotification(message="When?", recipient="1", schema=schema))
    assert sent.schema == schema
    flow, _ = build_form_flow(schema)
    drawn = flow["screens"][0]["layout"]["children"]
    assert drawn[0]["type"] == "TextInput"
    assert drawn[1]["type"] == "If"
    assert drawn[1]["condition"] == "${form.at} == ${data.why__when_0}"
    assert build_flow_data(schema, {}, None)["why__when_0"] == at
    with pytest.raises(ChannelInputError, match="'why': visibleWhen compares the date-time 'at' with a value"):
        with_split_date_times(sent.model_copy(update={"time_zone": _ZONE}))
