"""How the review page of a form reads each choice field back."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_channel_whatsapp.flows import build_form_flow
from tai42_channel_whatsapp.flows_readback import named_option_fields
from tai42_channel_whatsapp.flows_send_data import build_flow_data

_ENUM = {"type": "string", "enum": ["Ana", "Ben"]}
_NAMED = {"type": "string", "oneOf": [{"const": "r1", "title": "Red"}, {"const": "b1", "title": "Blue"}]}
_NAMED_CHIPS = {**_NAMED, "control": "chips"}
_NAMED_BOXES = {"type": "array", "items": _NAMED}
_REACTIONS = {"field_changed": [], "page_advanced": ["Ask"], "submitted": False, "choices": []}
_EMPTY = {"type": "TextBody", "text": "`'Asked: '`"}


def _form(prop: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    pages = [
        {"title": "Ask", "kind": "input", "elements": [{"kind": "field", "name": "asked"}]},
        {"title": "Check", "kind": "review", "elements": []},
    ]
    return {"type": "object", "properties": {"asked": {"title": "Asked", **prop}}}, pages


def _screens(prop: dict[str, Any], options: list[dict[str, Any]] | None = None, **kwargs: Any) -> list[dict[str, Any]]:
    schema, pages = _form(prop)
    sent = {} if options is None else {"asked": options}
    flow, _ = build_form_flow(
        schema, pages, set(sent), named_options=named_option_fields(schema["properties"], sent), **kwargs
    )
    return flow["screens"]


def _line(screens: list[dict[str, Any]]) -> dict[str, Any]:
    [line, _] = screens[-1]["layout"]["children"]
    return line


def _text(reference: str) -> dict[str, Any]:
    return {"type": "TextBody", "text": f"`'Asked: ' ${{data.{reference}}}`"}


@pytest.mark.parametrize(
    "prop",
    [
        _ENUM,
        {**_ENUM, "control": "dropdown"},
        {**_ENUM, "control": "chips"},
        {"type": "array", "items": _ENUM},
        {"type": "string", "oneOf": [{"const": "Ana"}, {"const": "Ben", "title": "Ben", "description": "second"}]},
    ],
)
def test_choices_named_by_their_values_are_read_back_as_one_text(prop: dict[str, Any]):
    screens = _screens(prop)
    assert _line(screens) == _text("asked__val")
    assert set(screens[-1]["data"]) == {"asked__val"}


@pytest.mark.parametrize("prop", [{"type": "string"}, {"type": "array", "items": {"type": "string"}}])
def test_a_sent_list_is_read_back_as_a_text_unless_it_names_its_choices(prop: dict[str, Any]):
    assert _line(_screens(prop, [{"value": "Ana"}, {"value": "Ben", "label": "Ben"}])) == _text("asked__val")
    drawn = _line(_screens(prop, [{"value": "r1", "label": "Red"}, {"value": "Ben"}]))
    assert (drawn["data-source"], drawn["init-value"], drawn["enabled"]) == (
        "${data.asked__ds}",
        "${data.asked__val}",
        False,
    )


@pytest.mark.parametrize("prop", [_NAMED_CHIPS, _NAMED_BOXES])
def test_named_choices_held_as_a_list_stay_the_disabled_control(prop: dict[str, Any]):
    screens = _screens(prop)
    assert _line(screens)["enabled"] is False
    assert "asked__ds" in screens[-1]["data"]


@pytest.mark.parametrize("prop", [_NAMED, {**_NAMED, "control": "dropdown"}])
def test_one_pick_of_named_choices_is_read_back_by_the_text_of_its_choice(prop: dict[str, Any]):
    assert _line(_screens(prop)) == {
        "type": "If",
        "condition": "${data.asked__val} != ''",
        "then": [
            {
                "type": "TextBody",
                "text": f"`'Asked: {name}'`",
                "visible": f"`${{data.asked__val}} == ${{data.asked__choice_{index}}}`",
            }
            for index, name in enumerate(("Red", "Blue"))
        ],
        "else": [_EMPTY],
    }


def test_the_values_of_named_choices_reach_the_review_page_with_the_send():
    schema, pages = _form(_NAMED)
    first, last = _screens(_NAMED)
    values = {"asked__choice_0": "r1", "asked__choice_1": "b1"}
    assert values.items() <= build_flow_data(schema, {}, {}, pages).items()
    payload = first["layout"]["children"][-1]["on-click-action"]["payload"]
    assert {key: f"${{data.{key}}}" for key in values}.items() <= payload.items()
    assert set(last["data"]) == set(payload) == {"asked__val", *values}
    assert set(values) <= set(first["data"])
    assert not set(values) & set(build_flow_data(schema, {}, {}, pages[:1]))


def test_a_name_is_read_back_as_written():
    name = 'It\'s `${data.x}` \\ "new"'
    [text, _] = _line(_screens({"type": "string", "oneOf": [{"const": "a", "title": name}, {"const": "b"}]}))["then"]
    assert text["text"] == "`'Asked: It\\'s \\`$' '{data.x}\\` \\\\ \"new\"'`"


def test_the_texts_of_named_choices_stand_flat_under_the_fields_own_condition():
    schema, _ = _form({**_NAMED, "visibleWhen": {"field": "owner", "equals": "Ana"}})
    schema["properties"] = {"owner": {"type": "string"}, **schema["properties"]}
    elements = [{"kind": "field", "name": name} for name in ("owner", "asked")]
    pages = [
        {"title": "Ask", "kind": "input", "elements": elements},
        {"title": "Check", "kind": "review", "elements": []},
    ]
    shown = build_form_flow(schema, pages)[0]["screens"][-1]["layout"]["children"][1]
    assert shown["condition"] == "${screen.SCREEN_A.form.owner} == ${screen.SCREEN_A.data.asked__when_0}"
    assert [(node["type"], node["visible"]) for node in shown["then"]] == [
        ("TextBody", "`${data.asked__val} == ${data.asked__choice_0}`"),
        ("TextBody", "`${data.asked__val} == ${data.asked__choice_1}`"),
        ("TextBody", "`${data.asked__val} == ''`"),
    ]


@pytest.mark.parametrize("prop", [_ENUM, _NAMED, _NAMED_CHIPS, _NAMED_BOXES])
def test_an_endpoint_driven_form_reads_every_choice_back_by_the_names_the_endpoint_writes(prop: dict[str, Any]):
    first, last = _screens(prop, reactions=_REACTIONS)
    assert _line([first, last]) == _text("asked__picked")
    assert last["data"]["asked__picked"] == {"type": "string", "__example__": ""}
    assert "asked__picked" not in first["data"]


def test_a_review_page_counts_a_choice_field_once_however_many_choices_it_names():
    named = {"type": "string", "oneOf": [{"const": f"v{n}", "title": f"Name {n}"} for n in range(60)]}
    assert len(_screens(named)[-1]["layout"]["children"]) == 2
