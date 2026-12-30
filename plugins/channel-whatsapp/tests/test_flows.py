"""``flows.build_form_flow`` — the answer-schema → publishable Flow JSON mapping: the
supported type subset, the unsupported-shape rejections, the letters-and-underscores
screen ids, the no-``Form`` control-level prefill, and the publish key."""

from __future__ import annotations

import itertools
import json
import re

import pytest
from tai42_contract.channels import ChannelInputError
from tai42_contract.interactions.models import BOOLEAN_WORDS

from tai42_channel_whatsapp.flows import (
    FALSE_LABEL,
    FORM_ENTRY_SCREEN,
    TRUE_LABEL,
    _canonical_hash_pages,
    build_form_flow,
    form_needs_endpoint,
)
from tai42_channel_whatsapp.flows_components import component_names, payload_labels
from tai42_channel_whatsapp.flows_send_data import build_flow_data, field_init_value
from tai42_channel_whatsapp.flows_visibility import form_ref

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_REFERENCE_RE = re.compile(r"\$\{(?:data|form|screen)\.([^}]+)\}")


def _assert_only_identifier_safe_wire_names(flow_json: dict) -> None:
    """Every component ``name``, screen-``data`` key, navigate-``payload`` key and
    ``${data.…}`` / ``${form.…}`` / ``${screen.….form.…}`` reference in the Flow is in Meta's identifier grammar.

    Two things are deliberately excluded — both may carry any character: the field LABEL
    (it keeps the property title, else the raw property name) and the terminal ``complete``
    action's payload KEYS (they are the human-readable completion labels).
    """
    for reference in _REFERENCE_RE.findall(json.dumps(flow_json)):
        assert all(_IDENTIFIER_RE.match(part) for part in reference.split(".")), reference

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if node.get("type") in {"TextInput", "Dropdown", "OptIn", "CalendarPicker"} and isinstance(
                node.get("name"), str
            ):
                assert _IDENTIFIER_RE.match(node["name"]), node["name"]
            if isinstance(node.get("data"), dict):
                for key in node["data"]:
                    assert _IDENTIFIER_RE.match(key), key
            action = node.get("on-click-action")
            if isinstance(action, dict) and action.get("name") == "navigate":
                for key in action.get("payload", {}):
                    assert _IDENTIFIER_RE.match(key), key
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(flow_json)


def _screen_children(flow_json: dict, index: int = 0) -> list[dict]:
    """A screen's children — the field components then the Footer, read DIRECTLY.

    There is no ``Form`` hop: the controls sit in the ``SingleColumnLayout`` children.
    """
    return flow_json["screens"][index]["layout"]["children"]


def _controls(flow_json: dict, index: int = 0) -> list[dict]:
    """A screen's field components (everything but the Footer)."""
    return [child for child in _screen_children(flow_json, index) if child["type"] != "Footer"]


# -- the single source of truth for the entry screen id ------------------------


def test_form_entry_screen_is_screen_a():
    assert FORM_ENTRY_SCREEN == "SCREEN_A"


# -- one screen per page, letters-only ids, no Form ----------------------------


def test_form_flow_one_page_is_one_dynamic_screen():
    schema = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}

    flow_json, _ = build_form_flow(schema)

    assert flow_json["version"] == "7.1"
    assert len(flow_json["screens"]) == 1
    screen = flow_json["screens"][0]
    assert screen["id"] == "SCREEN_A"
    assert screen["terminal"] is True
    assert screen["layout"]["type"] == "SingleColumnLayout"
    field = _controls(flow_json)[0]
    # Every control reads its init-value from the screen data (so a send can prefill it).
    assert field["type"] == "TextInput"
    assert field["init-value"] == "${data.note__init}"
    # A single-screen flow needs no routing model.
    assert "routing_model" not in flow_json


def test_form_flow_one_screen_per_page():
    schema = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}}
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "a"}]},
        {"title": "Second", "elements": [{"kind": "field", "name": "b"}]},
    ]

    flow_json, _ = build_form_flow(schema, pages)

    assert [s["id"] for s in flow_json["screens"]] == ["SCREEN_A", "SCREEN_B"]
    assert [s["title"] for s in flow_json["screens"]] == ["First", "Second"]
    assert flow_json["screens"][0]["terminal"] is False
    assert flow_json["screens"][1]["terminal"] is True
    assert flow_json["routing_model"] == {"SCREEN_A": ["SCREEN_B"], "SCREEN_B": []}
    # The terminal screen completes with the flat union of every field: this screen's
    # value through the form-input reference, an earlier one from its __val carrier.
    footer = _screen_children(flow_json, 1)[-1]
    assert footer["on-click-action"]["name"] == "complete"
    assert footer["on-click-action"]["payload"] == {"a": "${data.a__val}", "b": "${form.b}"}
    # The first step navigates forward, carrying its collected value on as ${form.<field>}.
    step_footer = _screen_children(flow_json, 0)[-1]
    assert step_footer["on-click-action"]["name"] == "navigate"
    assert step_footer["on-click-action"]["next"] == {"type": "screen", "name": "SCREEN_B"}
    assert step_footer["on-click-action"]["payload"]["a__val"] == "${form.a}"


# -- the field-component mapping (each keeps its init-value) --------------------


def test_string_maps_to_text_input_with_title_label():
    schema = {"type": "object", "properties": {"note": {"type": "string", "title": "Your note"}}, "required": []}

    field = _controls(build_form_flow(schema)[0])[0]
    assert field == {
        "type": "TextInput",
        "name": "note",
        "label": "Your note",
        "required": False,
        "init-value": "${data.note__init}",
        "error-message": "${data.note__err}",
    }


def test_label_falls_back_to_property_name():
    schema = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}

    field = _controls(build_form_flow(schema)[0])[0]
    assert field == {
        "type": "TextInput",
        "name": "note",
        "label": "note",
        "required": True,
        "init-value": "${data.note__init}",
        "error-message": "${data.note__err}",
    }


@pytest.mark.parametrize("title", ["", "   ", "\t\n", 123, None, ["x"]])
def test_blank_or_non_string_title_falls_back_to_property_name(title: object):
    # A title that is not a string, or is empty / whitespace-only, counts as absent — WhatsApp
    # cannot show a blank field label or completion-payload key — so BOTH the rendered control
    # label and the completion-payload key fall back to the property name.
    schema = {"type": "object", "properties": {"note": {"type": "string", "title": title}}, "required": []}

    field = _controls(build_form_flow(schema)[0])[0]
    assert field["label"] == "note"
    assert payload_labels(schema["properties"]) == {"note": "note"}


def test_short_string_enum_maps_to_radio_group():
    # An enum at or below the radio threshold (5) renders as a RadioButtonsGroup — the short-list
    # control — still reading a dynamic data-source so a per-send option list can replace it.
    schema = {
        "type": "object",
        "properties": {"pick": {"type": "string", "enum": ["a", "b", "c"]}},
        "required": ["pick"],
    }

    field = _controls(build_form_flow(schema)[0])[0]
    assert field == {
        "type": "RadioButtonsGroup",
        "name": "pick",
        "label": "pick",
        "required": True,
        "data-source": "${data.pick__ds}",
        "init-value": "${data.pick__init}",
        "error-message": "${data.pick__err}",
    }


def test_long_string_enum_maps_to_dropdown():
    # An enum above the radio threshold stays a Dropdown.
    schema = {
        "type": "object",
        "properties": {"pick": {"type": "string", "enum": ["a", "b", "c", "d", "e", "f"]}},
        "required": ["pick"],
    }

    field = _controls(build_form_flow(schema)[0])[0]
    assert field["type"] == "Dropdown"
    assert field["data-source"] == "${data.pick__ds}"


def test_option_bearing_string_without_enum_stays_dropdown():
    # A string marked option-bearing by the ask (per-send options, no schema enum) has no fixed
    # option count at publish, so it stays the dynamic Dropdown (never a radio group).
    schema = {"type": "object", "properties": {"pick": {"type": "string"}}, "required": ["pick"]}

    field = _controls(build_form_flow(schema, option_fields={"pick"})[0])[0]
    assert field["type"] == "Dropdown"
    assert field["data-source"] == "${data.pick__ds}"


def test_boolean_maps_to_optin_with_init_value():
    schema = {"type": "object", "properties": {"agree": {"type": "boolean"}}, "required": []}

    field = _controls(build_form_flow(schema)[0])[0]
    assert field == {
        "type": "OptIn",
        "name": "agree",
        "label": "agree",
        "required": False,
        "init-value": "${data.agree__init}",
    }


@pytest.mark.parametrize("json_type", ["integer", "number"])
def test_integer_and_number_map_to_number_text_input(json_type: str):
    schema = {"type": "object", "properties": {"level": {"type": json_type}}, "required": ["level"]}

    field = _controls(build_form_flow(schema)[0])[0]
    # An integer also draws the whole-number shape as a native pattern, whose helper text Meta requires.
    whole = {"pattern": "^-?[0-9]+$", "helper-text": "A whole number, like 42"} if json_type == "integer" else {}
    assert field == {
        "type": "TextInput",
        "name": "level",
        "label": "level",
        "required": True,
        "input-type": "number",
        "init-value": "${data.level__init}",
        **whole,
        "error-message": "${data.level__err}",
    }


# -- the string inputMode → TextInput keyboard mapping -------------------------


@pytest.mark.parametrize(
    ("mode", "input_type"),
    [("numeric", "number"), ("decimal", "number"), ("tel", "phone"), ("email", "email")],
)
def test_string_input_mode_draws_the_matching_keyboard(mode: str, input_type: str):
    # A string field's ``inputMode`` selects Meta's ``input-type`` keyboard: a numeric keypad for
    # ``numeric``/``decimal`` (its keypad admits a decimal separator), the phone keypad for ``tel``,
    # the email keyboard for ``email``. The value still arrives as the typed string.
    schema = {"type": "object", "properties": {"field": {"type": "string", "inputMode": mode}}, "required": ["field"]}

    field = _controls(build_form_flow(schema)[0])[0]
    assert field == {
        "type": "TextInput",
        "name": "field",
        "label": "field",
        "required": True,
        "input-type": input_type,
        "init-value": "${data.field__init}",
        "error-message": "${data.field__err}",
    }


@pytest.mark.parametrize("mode", ["url", "text"])
def test_string_input_mode_url_and_text_stay_a_plain_text_input(mode: str):
    # ``text`` is the identity (no keyboard hint); ``url`` degrades to the plain text field because
    # Meta's TextInput has no ``url`` input-type. Both emit the plain TextInput, byte-identical to a
    # string field with no ``inputMode`` at all.
    schema = {"type": "object", "properties": {"field": {"type": "string", "inputMode": mode}}, "required": ["field"]}

    field = _controls(build_form_flow(schema)[0])[0]
    assert field == {
        "type": "TextInput",
        "name": "field",
        "label": "field",
        "required": True,
        "init-value": "${data.field__init}",
        "error-message": "${data.field__err}",
    }


def test_string_input_mode_text_is_byte_identical_to_absent():
    plain = {"type": "object", "properties": {"field": {"type": "string"}}, "required": ["field"]}
    with_text = {
        "type": "object",
        "properties": {"field": {"type": "string", "inputMode": "text"}},
        "required": ["field"],
    }

    assert _controls(build_form_flow(plain)[0])[0] == _controls(build_form_flow(with_text)[0])[0]


def test_string_bogus_input_mode_raises_channel_input_error_naming_the_property():
    schema = {
        "type": "object",
        "properties": {"field": {"type": "string", "inputMode": "bogus"}},
        "required": ["field"],
    }

    with pytest.raises(ChannelInputError, match="'field'"):
        build_form_flow(schema)


def test_bogus_input_mode_surfaces_as_value_error_at_ask_time():
    # The ask-time hook turns the builder's ``ChannelInputError`` into the ``ValueError`` the
    # chokepoint expects, so an out-of-set inputMode is refused before any state is written.
    from tai42_channel_whatsapp import WhatsAppChannel

    schema = {
        "type": "object",
        "properties": {"field": {"type": "string", "inputMode": "bogus"}},
        "required": ["field"],
    }

    with pytest.raises(ValueError, match="'field'"):
        WhatsAppChannel().validate_form_schema(schema, "question", ())


# -- control: chips → ChipsSelector -------------------------------------------


def test_string_enum_chips_renders_a_single_pick_chips_selector():
    schema = {
        "type": "object",
        "properties": {"pick": {"type": "string", "enum": ["a", "b", "c"], "control": "chips"}},
        "required": ["pick"],
    }
    field = _controls(build_form_flow(schema)[0])[0]
    assert field == {
        "type": "ChipsSelector",
        "name": "pick",
        "label": "pick",
        "required": True,
        "data-source": "${data.pick__ds}",
        "init-value": "${data.pick__init}",
        "max-selected-items": 1,
    }
    # The single-pick control's init is an array-typed carrier (a one-element list on the wire).
    assert build_flow_data(schema, {"pick": "b"}, {}) == {
        "pick__init": ["b"],
        "pick__ds": [{"id": "a", "title": "a"}, {"id": "b", "title": "b"}, {"id": "c", "title": "c"}],
    }
    assert build_flow_data(schema, {}, {})["pick__init"] == []


def test_array_chips_renders_a_multi_pick_chips_selector_with_selection_bounds():
    schema = {
        "type": "object",
        "properties": {
            "picks": {
                "type": "array",
                "items": {"type": "string", "enum": ["a", "b", "c"]},
                "control": "chips",
                "minItems": 1,
                "maxItems": 2,
            }
        },
        "required": ["picks"],
    }
    field = _controls(build_form_flow(schema)[0])[0]
    assert field["type"] == "ChipsSelector"
    assert field["min-selected-items"] == 1
    assert field["max-selected-items"] == 2
    # A multi-pick answer is a list and needs no unwrap; its init stays the list.
    assert build_flow_data(schema, {"picks": ["a", "b"]}, {})["picks__init"] == ["a", "b"]


def test_array_chips_without_max_items_defaults_the_vendor_ceiling_and_a_required_floor():
    schema = {
        "type": "object",
        "properties": {"picks": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}, "control": "chips"}},
        "required": ["picks"],
    }
    field = _controls(build_form_flow(schema)[0])[0]
    assert field["max-selected-items"] == 20  # Meta's ceiling when no maxItems is modeled
    assert field["min-selected-items"] == 1  # a required array with no minItems floor demands one pick


def test_chips_under_a_condition_draw_in_a_flow_version_that_takes_them_there():
    named = [{"const": "r1", "title": "Red one"}, {"const": "b1", "title": "Blue one"}]
    chips = {"type": "array", "items": {"type": "string", "oneOf": named}, "control": "chips"}
    shown = {"visibleWhen": {"field": "owner", "equals": "Ana"}}
    properties = {"owner": {"type": "string"}, "near": {**chips, **shown}, "late": {**chips, **shown}}
    pages = [*_keypad_pages(("owner", "near"), ("late",)), {"title": "Review", "elements": [], "kind": "review"}]
    flow_json, _ = build_form_flow({"type": "object", "properties": properties}, pages)
    drawn = [
        [(node["condition"], node["then"][0]["type"]) for node in _controls(flow_json, index) if node["type"] == "If"]
        for index in range(3)
    ]
    near, late = "${form.owner} == ${data.near__when_0}", "${data.owner__val} == ${data.late__when_0}"
    assert drawn == [
        [(near, "ChipsSelector")],
        [(late, "ChipsSelector")],
        [
            (near.replace("${", "${screen.SCREEN_A."), "ChipsSelector"),
            (late.replace("${", "${screen.SCREEN_B."), "ChipsSelector"),
        ],
    ]
    # Meta refuses a ChipsSelector inside an ``If`` below 7.1.
    assert tuple(int(part) for part in flow_json["version"].split(".")) >= (7, 1)


@pytest.mark.parametrize("count", [1, 21])
def test_chips_outside_meta_bounds_degrades_to_the_default_control(count: int):
    # Fewer than 2 or more than 20 choices cannot render as a ChipsSelector, so the field DEGRADES to
    # the shape's default control (a named, documented degrade) — a radio/dropdown here.
    enum = [f"opt{n}" for n in range(count)]
    kind = "RadioButtonsGroup" if count <= 5 else "Dropdown"
    schema = {
        "type": "object",
        "properties": {"pick": {"type": "string", "enum": enum, "control": "chips"}},
        "required": ["pick"],
    }
    field = _controls(build_form_flow(schema)[0])[0]
    assert field["type"] == kind
    # The degraded control's value is the scalar string, so its init is the empty string, not a list.
    assert build_flow_data(schema, {}, {})["pick__init"] == ""


# -- control: dropdown → Dropdown ---------------------------------------------


@pytest.mark.parametrize("count", [1, 3, 6])
def test_string_enum_dropdown_renders_a_dropdown_at_any_length(count: int):
    enum = [f"opt{n}" for n in range(count)]
    schema = {
        "type": "object",
        "properties": {"pick": {"type": "string", "enum": enum, "control": "dropdown"}},
        "required": ["pick"],
    }
    field = _controls(build_form_flow(schema)[0])[0]
    assert field["type"] == "Dropdown"
    assert field["required"] is True
    data = build_flow_data(schema, {}, {})
    assert data["pick__init"] == ""
    assert [option["id"] for option in data["pick__ds"]] == enum


def test_array_dropdown_renders_the_checkbox_group():
    # Flows has no dropdown that takes several choices.
    prop = {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}, "control": "dropdown"}
    field = _controls(build_form_flow({"type": "object", "properties": {"picks": prop}})[0])[0]
    assert field["type"] == "CheckboxGroup"


# -- control: radio → RadioButtonsGroup ----------------------------------------


@pytest.mark.parametrize("count", [1, 6, 20])
def test_string_enum_radio_renders_round_buttons_at_any_length(count: int):
    prop = {"type": "string", "enum": [f"opt{n}" for n in range(count)], "control": "radio"}
    field = _controls(build_form_flow({"type": "object", "properties": {"pick": prop}})[0])[0]
    assert field["type"] == "RadioButtonsGroup"


@pytest.mark.parametrize(
    ("control", "drawn"), [("radio", "RadioButtonsGroup"), ("dropdown", "Dropdown"), ("chips", "Dropdown")]
)
def test_a_choice_control_with_no_declared_list_draws_the_list_of_the_send(control: str, drawn: str):
    schema = {"type": "object", "properties": {"pick": {"type": "string", "control": control}}}
    at_the_ask = _controls(build_form_flow(schema)[0])[0]
    at_the_send = _controls(build_form_flow(schema, option_fields={"pick"})[0])[0]
    assert at_the_ask["type"] == at_the_send["type"] == drawn
    assert at_the_send["data-source"] == "${data.pick__ds}"
    data = build_flow_data(schema, {}, {"pick": [{"value": "a", "label": "Alpha"}, {"value": "b"}]})
    assert data["pick__ds"] == [{"id": "a", "title": "Alpha"}, {"id": "b", "title": "b"}]


def test_an_array_choice_control_with_no_declared_list_draws_the_checkbox_group():
    prop = {"type": "array", "items": {"type": "string"}, "control": "dropdown"}
    field = _controls(build_form_flow({"type": "object", "properties": {"picks": prop}})[0])[0]
    assert field["type"] == "CheckboxGroup"


def test_radio_past_metas_cap_is_refused_at_the_ask_and_at_the_send():
    codes = [f"opt{n}" for n in range(21)]
    refusal = "property 'pick' has control 'radio' with 21 options; WhatsApp draws at most 20 radio buttons"
    with pytest.raises(ChannelInputError, match=refusal):
        build_form_flow(
            {"type": "object", "properties": {"pick": {"type": "string", "enum": codes, "control": "radio"}}}
        )
    sent = {"type": "object", "properties": {"pick": {"type": "string", "control": "radio"}}}
    with pytest.raises(ChannelInputError, match=refusal):
        build_flow_data(sent, {}, {"pick": [{"value": code} for code in codes]})


# -- control: radio on a boolean → two radio buttons, unpicked until answered ---


def _radio_boolean(**extra):
    return {"type": "object", "properties": {"ok": {"type": "boolean", "control": "radio", "title": "OK"}, **extra}}


def test_a_booleans_own_words_are_the_contracts():
    assert (TRUE_LABEL, FALSE_LABEL) == BOOLEAN_WORDS


def test_a_boolean_under_radio_draws_two_radio_buttons_in_its_words():
    [control] = _controls(build_form_flow(_radio_boolean())[0])
    assert control["type"] == "RadioButtonsGroup"
    assert control["data-source"] == [{"id": "true", "title": "Yes"}, {"id": "false", "title": "No"}]
    [worded] = _controls(build_form_flow(_radio_boolean(), boolean_words={"ok": ("Sí", "Nunca")})[0])
    assert [row["title"] for row in worded["data-source"]] == ["Sí", "Nunca"]


@pytest.mark.parametrize(("values", "init"), [({}, ""), ({"ok": True}, "true"), ({"ok": False}, "false")])
def test_a_boolean_under_radio_starts_unpicked_or_on_its_prefill(values, init):
    assert build_flow_data(_radio_boolean(), values, {})["ok__init"] == init
    screen = build_form_flow(_radio_boolean())[0]["screens"][0]
    assert screen["data"]["ok__init"]["type"] == "string"


def test_a_field_shown_by_a_boolean_under_radio_is_compared_as_its_radio_holds_it():
    shown = {"type": "string", "visibleWhen": {"field": "ok", "equals": False}}
    schema = _radio_boolean(why=shown)
    screen = build_form_flow(schema)[0]["screens"][0]
    assert "${form.ok} == ${data.why__when_0}" in json.dumps(screen["layout"], ensure_ascii=False)
    assert screen["data"]["why__when_0"]["type"] == "string"
    assert build_flow_data(schema, {}, None)["why__when_0"] == "false"


def test_the_review_of_a_boolean_under_radio_tells_no_answer_from_the_false_word():
    pages = [
        {"title": "Ask", "elements": [{"kind": "field", "name": "ok"}]},
        {"title": "Check", "kind": "review", "elements": []},
    ]
    review = build_form_flow(_radio_boolean(), pages)[0]["screens"][-1]
    [line] = [node for node in review["layout"]["children"] if node["type"] == "If"]
    assert line["condition"] == "${data.ok__val} == 'true'"
    assert line["then"] == [{"type": "TextBody", "text": "OK: Yes"}]
    [no_line] = line["else"]
    assert no_line["condition"] == "${data.ok__val} == 'false'"
    assert no_line["then"] == [{"type": "TextBody", "text": "OK: No"}]
    assert no_line["else"] == [{"type": "TextBody", "text": "OK: "}]


# -- named choices → the name shown, the value submitted ----------------------


def test_named_choices_send_their_names_as_titles_and_need_no_endpoint():
    named = [{"const": "IL", "title": "Israel"}, {"const": "FR", "title": "France", "description": "Mainland"}]
    schema = {
        "type": "object",
        "properties": {
            "one": {"type": "string", "oneOf": named},
            "chips": {"type": "string", "oneOf": named, "control": "chips"},
            "many": {"type": "array", "items": {"type": "string", "oneOf": named}},
        },
    }
    flow_json = build_form_flow(schema)[0]
    assert [field["type"] for field in _controls(flow_json)] == ["RadioButtonsGroup", "ChipsSelector", "CheckboxGroup"]
    assert "data_api_version" not in flow_json
    data = build_flow_data(schema, {"one": "FR"}, {})
    rows = [{"id": "IL", "title": "Israel"}, {"id": "FR", "title": "France", "description": "Mainland"}]
    assert (data["one__init"], data["one__ds"], data["many__ds"]) == ("FR", rows, rows)
    assert data["chips__ds"] == [rows[0], {"id": "FR", "title": "France — Mainland"}]


# -- control: textarea / drawn maxLength / minLength --------------------------


def test_string_textarea_control_renders_a_text_area_with_max_length():
    schema = {
        "type": "object",
        "properties": {"notes": {"type": "string", "control": "textarea", "maxLength": 500}},
        "required": ["notes"],
    }
    field = _controls(build_form_flow(schema)[0])[0]
    assert field == {
        "type": "TextArea",
        "name": "notes",
        "label": "notes",
        "required": True,
        "max-length": 500,
        "init-value": "${data.notes__init}",
        "error-message": "${data.notes__err}",
    }


def test_string_textarea_without_max_length_omits_it():
    schema = {
        "type": "object",
        "properties": {"notes": {"type": "string", "control": "textarea"}},
        "required": ["notes"],
    }
    field = _controls(build_form_flow(schema)[0])[0]
    assert field["type"] == "TextArea"
    assert "max-length" not in field


def test_single_line_text_input_draws_max_chars_and_min_chars_from_length_bounds():
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string", "maxLength": 80, "minLength": 2}},
        "required": ["name"],
    }
    field = _controls(build_form_flow(schema)[0])[0]
    assert field["type"] == "TextInput"
    assert field["max-chars"] == 80
    assert field["min-chars"] == 2


# -- the format: date → CalendarPicker mapping --------------------------------


def test_string_with_format_date_maps_to_a_single_calendar_picker_carrying_required():
    # Every date draws a single-mode CalendarPicker: unlike the DatePicker it carries ``required``.
    schema = {
        "type": "object",
        "properties": {"when": {"type": "string", "format": "date", "title": "Pick a date"}},
        "required": ["when"],
    }

    field = _controls(build_form_flow(schema)[0])[0]
    assert field == {
        "type": "CalendarPicker",
        "name": "when",
        "label": "Pick a date",
        "mode": "single",
        "required": True,
        "init-value": "${data.when__init}",
        "error-message": "${data.when__err}",
    }


@pytest.mark.parametrize("fmt", ["time", "date-time"])
def test_string_with_format_time_or_date_time_stays_text_input(fmt: str):
    # The vendor has no time-of-day picker, so these render as a text input carrying the platform's
    # format regex as its native pattern; the data endpoint and the answer door check the calendar.
    schema = {"type": "object", "properties": {"at": {"type": "string", "format": fmt}}, "required": ["at"]}

    field = _controls(build_form_flow(schema)[0])[0]
    assert field["type"] == "TextInput"
    assert field["required"] is True
    assert field["pattern"].startswith("^[0-9]")
    assert field["helper-text"].startswith("A time as HH:MM" if fmt == "time" else "Date, time and zone")
    assert field["error-message"] == "${data.at__err}"


def test_enum_outranks_format_date_and_still_renders_a_choice():
    # An explicit choice list is a stronger instruction than a format hint; a short enum renders
    # as the radio short-list control rather than a date picker.
    schema = {
        "type": "object",
        "properties": {"day": {"type": "string", "format": "date", "enum": ["2026-09-27", "2026-09-28"]}},
        "required": ["day"],
    }

    field = _controls(build_form_flow(schema)[0])[0]
    assert field["type"] == "RadioButtonsGroup"


def test_option_bearing_outranks_format_date_and_still_renders_a_dropdown():
    schema = {"type": "object", "properties": {"day": {"type": "string", "format": "date"}}, "required": ["day"]}

    field = _controls(build_form_flow(schema, None, {"day"})[0])[0]
    assert field["type"] == "Dropdown"


def test_valid_date_prefill_rides_as_the_init_string():
    schema = {"type": "object", "properties": {"when": {"type": "string", "format": "date"}}, "required": ["when"]}

    data = build_flow_data(schema, {"when": "2026-09-27"}, {})
    assert data["when__init"] == "2026-09-27"


def test_absent_date_prefill_defaults_to_empty_string():
    schema = {"type": "object", "properties": {"when": {"type": "string", "format": "date"}}, "required": ["when"]}

    data = build_flow_data(schema, {}, {})
    assert data["when__init"] == ""


@pytest.mark.parametrize(
    ("prop", "empty"),
    [
        ({"type": "string"}, ""),
        ({"type": "string", "format": "date"}, ""),
        ({"type": "integer"}, ""),
        ({"type": "string", "enum": ["a", "b"]}, ""),
        ({"type": "string", "enum": ["a", "b"], "control": "chips"}, []),
        ({"type": "array", "items": {"type": "string", "enum": ["a", "b"]}}, []),
        ({"type": "boolean"}, False),
    ],
)
def test_a_none_value_reads_as_unfilled_and_takes_the_controls_empty_default(prop: dict, empty: object):
    assert field_init_value("f", prop, {"f": None}) == empty


@pytest.mark.parametrize(
    "bad", ["27/09/2026", "2026-9-7", "2026-13-40", "not-a-date", "20260927", "2026-09-27T00:00", 5]
)
def test_invalid_date_prefill_is_refused_naming_the_property(bad: object):
    schema = {"type": "object", "properties": {"when": {"type": "string", "format": "date"}}, "required": ["when"]}

    with pytest.raises(ChannelInputError, match="when"):
        build_flow_data(schema, {"when": bad}, {})


# -- the vendor-legality invariants (no Form, control-level init-value, letters ids) --


def test_no_screen_carries_a_form_node():
    # The vendor rejects a control-level init-value inside a Form; no screen carries one.
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}, "b": {"type": "boolean"}, "c": {"type": "string", "enum": ["x"]}},
    }
    pages = [
        {"title": "One", "elements": [{"kind": "field", "name": "a"}, {"kind": "field", "name": "b"}]},
        {"title": "Two", "elements": [{"kind": "field", "name": "c"}]},
    ]

    flow_json, _ = build_form_flow(schema, pages)

    for screen in flow_json["screens"]:
        assert screen["layout"]["type"] == "SingleColumnLayout"
        assert all(child["type"] != "Form" for child in screen["layout"]["children"])


def test_every_control_carries_its_init_value():
    schema = {
        "type": "object",
        "properties": {
            "s": {"type": "string"},
            "n": {"type": "integer"},
            "flag": {"type": "boolean"},
            "pick": {"type": "string", "enum": ["x", "y"]},
        },
    }

    flow_json, _ = build_form_flow(schema)

    for control in _controls(flow_json):
        assert control["init-value"] == f"${{data.{control['name']}__init}}"


def test_every_screen_id_is_letters_and_underscores_past_nine():
    # Eleven pages exercise a two-digit index (SCREEN_BA at page 10), proving the
    # scheme stays letters-only past nine.
    props = {f"f{i}": {"type": "string"} for i in range(11)}
    pages = [{"title": f"P{i}", "elements": [{"kind": "field", "name": f"f{i}"}]} for i in range(11)]

    flow_json, _ = build_form_flow({"type": "object", "properties": props}, pages)

    ids = [s["id"] for s in flow_json["screens"]]
    assert ids[0] == "SCREEN_A"
    assert ids[9] == "SCREEN_J"
    assert ids[10] == "SCREEN_BA"
    for screen_id in ids:
        assert re.fullmatch(r"[A-Za-z_]+", screen_id)


def test_local_field_references_use_the_form_input_spelling():
    # A value on THIS screen is read as ${form.<field>} (Meta's reference for data the
    # user entered); an earlier screen's value rides forward as ${data.<field>__val}.
    schema = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}}
    pages = [
        {"title": "1", "elements": [{"kind": "field", "name": "a"}]},
        {"title": "2", "elements": [{"kind": "field", "name": "b"}]},
    ]

    flow_json, _ = build_form_flow(schema, pages)

    step_payload = _screen_children(flow_json, 0)[-1]["on-click-action"]["payload"]
    assert step_payload["a__val"] == "${form.a}"  # this-screen value, form-input spelling
    terminal_payload = _screen_children(flow_json, 1)[-1]["on-click-action"]["payload"]
    assert terminal_payload["b"] == "${form.b}"  # this-screen value on the terminal
    assert terminal_payload["a"] == "${data.a__val}"  # earlier value from its carrier


def test_every_reference_in_the_emitted_flow_is_a_form_or_data_reference():
    # Meta resolves a control's just-filled value through the form-input reference
    # ${form.<name>} and a value passed down (the navigate carrier) through ${data.<name>};
    # every reference the emitted Flow carries is one of those two grammars, so nothing
    # comes back to the sender as a literal, unresolved reference string.
    schema = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}}
    pages = [
        {"title": "1", "elements": [{"kind": "field", "name": "a"}]},
        {"title": "2", "elements": [{"kind": "field", "name": "b"}]},
    ]

    flow_json, _ = build_form_flow(schema, pages)

    references = re.findall(r"\$\{[^}]+\}", json.dumps(flow_json))
    assert references  # the flow does carry references
    for reference in references:
        assert reference.startswith(("${form.", "${data.")), reference


def test_a_boolean_a_string_and_a_dropdown_are_each_prefilled():
    # build_flow_data fills each control type's __init (boolean as a Python bool) and a
    # dropdown's __ds, so the send injects the prefill the controls read.
    schema = {
        "type": "object",
        "properties": {
            "note": {"type": "string"},
            "agree": {"type": "boolean"},
            "tier": {"type": "string", "enum": ["gold", "silver"]},
        },
    }

    data = build_flow_data(schema, {"note": "hi", "agree": True}, {})

    assert data["note__init"] == "hi"
    assert data["agree__init"] is True
    assert data["tier__init"] == ""
    assert data["tier__ds"] == [{"id": "gold", "title": "gold"}, {"id": "silver", "title": "silver"}]


# -- the ask-time refusals, through build_form_flow ----------------------------


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param({"type": "array", "items": {"type": "string"}}, id="top-level-array"),
        pytest.param({"type": "object", "properties": {}}, id="empty-properties"),
        pytest.param({"type": "object"}, id="no-properties"),
        pytest.param({"type": "object", "properties": {"x": {"type": "object"}}}, id="nested-object"),
        pytest.param({"type": "object", "properties": {"x": {"type": "array"}}}, id="array-property"),
        pytest.param({"type": "object", "properties": {"x": {"oneOf": [{"type": "string"}]}}}, id="oneOf"),
        pytest.param({"type": "object", "properties": {"x": {"type": "unknown"}}}, id="unknown-type"),
    ],
)
def test_unsupported_schema_raises_naming_the_property(schema: dict):
    with pytest.raises(ChannelInputError):
        build_form_flow(schema)


def test_unsupported_property_error_names_the_property():
    schema = {"type": "object", "properties": {"widget": {"type": "object"}}, "required": []}
    with pytest.raises(ChannelInputError, match="'widget'"):
        build_form_flow(schema)


@pytest.mark.parametrize(
    "enum",
    [pytest.param([], id="empty"), pytest.param([1, 2], id="non-string-member"), pytest.param("ab", id="not-a-list")],
)
def test_string_enum_must_be_non_empty_list_of_strings(enum: object):
    # A string enum must be a non-empty list of strings — the per-send validator refuses
    # anything else, so the builder that actually sends refuses a malformed enum.
    schema = {"type": "object", "properties": {"pick": {"type": "string", "enum": enum}}, "required": []}
    with pytest.raises(ChannelInputError, match="'pick'"):
        build_form_flow(schema)


def test_required_must_be_a_list_of_strings():
    schema = {"type": "object", "properties": {"note": {"type": "string"}}, "required": "note"}
    with pytest.raises(ChannelInputError, match="'required'"):
        build_form_flow(schema)


def test_property_value_must_be_an_object():
    schema = {"type": "object", "properties": {"note": "string"}, "required": []}
    with pytest.raises(ChannelInputError, match="'note'"):
        build_form_flow(schema)


def test_reserved_flow_token_property_is_refused():
    # ``flow_token`` is Meta's own key on the Flow response; the reply handler strips
    # it, so a field of that name is unanswerable. The mapper refuses it up front.
    schema = {"type": "object", "properties": {"flow_token": {"type": "string"}}, "required": []}
    with pytest.raises(ChannelInputError, match=r"'flow_token'.*reserved"):
        build_form_flow(schema)


# -- the publish key ------------------------------------------------------------


def test_form_flow_key_differs_when_pages_differ():
    schema = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}}
    _, key_one_page = build_form_flow(schema)
    _, key_two_pages = build_form_flow(
        schema,
        [
            {"title": "1", "elements": [{"kind": "field", "name": "a"}]},
            {"title": "2", "elements": [{"kind": "field", "name": "b"}]},
        ],
    )
    _, key_other_split = build_form_flow(
        schema, [{"title": "1", "elements": [{"kind": "field", "name": "a"}, {"kind": "field", "name": "b"}]}]
    )

    assert key_one_page != key_two_pages
    assert key_two_pages != key_other_split


def test_form_flow_reuses_the_key_for_an_unchanged_triple():
    # The same (schema, pages, option_fields) triple reuses one published Flow.
    schema = {"type": "object", "properties": {"note": {"type": "string"}}}
    _, first = build_form_flow(schema, None, {"note"})
    _, second = build_form_flow(schema, None, {"note"})
    assert first == second


def test_form_flow_option_bearing_string_renders_a_dropdown_and_keys_its_own_flow():
    # A plain string property the ask marks option-bearing renders a dynamic Dropdown
    # (parity with web/Slack), and that set joins the publish key.
    schema = {"type": "object", "properties": {"note": {"type": "string"}}}

    plain_json, enum_only_key = build_form_flow(schema)
    option_json, option_key = build_form_flow(schema, None, {"note"})

    assert _controls(plain_json)[0]["type"] == "TextInput"
    dropdown = _controls(option_json)[0]
    assert dropdown["type"] == "Dropdown"
    assert dropdown["data-source"] == "${data.note__ds}"
    assert dropdown["init-value"] == "${data.note__init}"
    assert option_key != enum_only_key


def test_page_button_label_labels_the_footer_else_the_generic_default():
    schema = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}}
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "a"}], "button_label": "Next step"},
        {"title": "Second", "elements": [{"kind": "field", "name": "b"}], "button_label": "Send it"},
    ]
    flow_json, _ = build_form_flow(schema, pages)
    assert _screen_children(flow_json, 0)[-1]["label"] == "Next step"  # the step footer
    assert _screen_children(flow_json, 1)[-1]["label"] == "Send it"  # the terminal footer
    # A page with no button_label keeps the generic defaults.
    plain, _ = build_form_flow(
        schema,
        [
            {"title": "1", "elements": [{"kind": "field", "name": "a"}]},
            {"title": "2", "elements": [{"kind": "field", "name": "b"}]},
        ],
    )
    assert _screen_children(plain, 0)[-1]["label"] == "Continue"
    assert _screen_children(plain, 1)[-1]["label"] == "Submit"


def test_page_button_label_over_the_cap_is_refused_naming_the_page():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    pages = [{"title": "Only", "elements": [{"kind": "field", "name": "a"}], "button_label": "x" * 36}]
    with pytest.raises(ChannelInputError, match="'Only'"):
        build_form_flow(schema, pages)


def test_form_title_is_the_page_less_screen_title_else_form():
    schema = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}
    titled, _ = build_form_flow(schema, form_title="Your details")
    assert titled["screens"][0]["title"] == "Your details"
    default, _ = build_form_flow(schema)
    assert default["screens"][0]["title"] == "Form"


def test_form_title_rekeys_a_page_less_flow_but_not_a_paged_one():
    # A page-less form_title is Flow JSON (the screen title), so it re-keys the published Flow; a
    # paged form shows each step's own title, so form_title does not change its emitted shape or key.
    schema = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}
    _, plain = build_form_flow(schema)
    _, titled = build_form_flow(schema, form_title="Your details")
    assert plain != titled
    pages = [{"title": "Step", "elements": [{"kind": "field", "name": "note"}]}]
    _, paged = build_form_flow(schema, pages)
    _, paged_titled = build_form_flow(schema, pages, form_title="Ignored")
    assert paged == paged_titled


def test_form_flow_key_folds_the_emitted_shape():
    # The key hashes the emitted flow_json, so a change to the emitted shape alone
    # re-keys — a corrected shape can never resolve a Flow published under an old shape.
    schema = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}
    flow_json, key = build_form_flow(schema)
    resolved_pages = [{"title": "Form", "elements": [{"kind": "field", "name": "note"}]}]
    assert _canonical_hash_pages(schema, resolved_pages, set(), flow_json) == key
    mutated = {**flow_json, "screens": []}
    assert _canonical_hash_pages(schema, resolved_pages, set(), mutated) != key
    # A date field's bound values ride the send: the key hashes the schema without them.
    bounded = {"type": "object", "properties": {"when": {"type": "string", "format": "date", "minDate": "2026-01-01"}}}
    bounded_json, bounded_key = build_form_flow(bounded)
    when_pages = [{"title": "Form", "elements": [{"kind": "field", "name": "when"}]}]
    stripped = {"type": "object", "properties": {"when": {"type": "string", "format": "date"}}}
    assert _canonical_hash_pages(stripped, when_pages, set(), bounded_json) == bounded_key


def test_form_flow_unknown_page_field_raises():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    with pytest.raises(ChannelInputError, match="ghost"):
        build_form_flow(schema, [{"title": "P", "elements": [{"kind": "field", "name": "ghost"}]}])


# -- build_flow_data (the per-send prefill/option data) ------------------------


def test_flow_data_carries_values_and_option_data_sources():
    schema = {
        "type": "object",
        "properties": {"tier": {"type": "string", "enum": ["gold"]}, "note": {"type": "string"}},
    }
    values = {"note": "hello"}
    options = {"tier": [{"value": "g", "label": "Gold"}, {"value": "s", "label": "Silver"}]}

    data = build_flow_data(schema, values, options)

    assert data["note__init"] == "hello"
    assert data["tier__init"] == ""
    # The per-send option list overrides the schema enum for this send.
    assert data["tier__ds"] == [{"id": "g", "title": "Gold"}, {"id": "s", "title": "Silver"}]


def test_flow_data_defaults_a_dropdown_to_the_schema_enum():
    schema = {"type": "object", "properties": {"tier": {"type": "string", "enum": ["gold", "silver"]}}}
    data = build_flow_data(schema, {}, {})
    assert data["tier__ds"] == [{"id": "gold", "title": "gold"}, {"id": "silver", "title": "silver"}]


def test_flow_data_per_send_options_on_a_plain_string_field_build_its_data_source():
    # Parity with web/Slack: an option-bearing plain string (no schema enum) takes a
    # per-send list — its published Flow renders a dynamic dropdown for it.
    schema = {"type": "object", "properties": {"note": {"type": "string"}}}

    data = build_flow_data(schema, {}, {"note": [{"value": "x", "label": "X"}, {"value": "y"}]})

    assert data["note__init"] == ""
    assert data["note__ds"] == [{"id": "x", "title": "X"}, {"id": "y", "title": "y"}]


def test_flow_data_per_send_options_on_a_non_string_field_raise_naming_it():
    # Only a string maps to a dropdown; options on a boolean can never be honored.
    schema = {"type": "object", "properties": {"agree": {"type": "boolean"}}}
    with pytest.raises(ChannelInputError, match="agree"):
        build_flow_data(schema, {}, {"agree": [{"value": "x"}]})


# -- the second line: a field's helper-text / caption and an option's description ----------


def test_field_description_renders_as_helper_text_on_text_and_date_controls():
    # A field's schema ``description`` draws as the control's ``helper-text`` on the controls Meta
    # allows it on (TextInput — string and number — and the date CalendarPicker).
    schema = {
        "type": "object",
        "properties": {
            "note": {"type": "string", "description": "Keep it short"},
            "count": {"type": "integer", "description": "A whole number"},
            "day": {"type": "string", "format": "date", "description": "When to start"},
            "slot": {"type": "string", "format": "date", "minDate": "2026-01-01", "description": "Within the window"},
        },
    }
    by_name = {c["name"]: c for c in _controls(build_form_flow(schema)[0])}
    assert [by_name[n]["type"] for n in ("note", "count", "day", "slot")] == [
        "TextInput",
        "TextInput",
        "CalendarPicker",
        "CalendarPicker",
    ]
    assert by_name["note"]["helper-text"] == "Keep it short"
    assert by_name["count"]["helper-text"] == "A whole number"
    assert by_name["day"]["helper-text"] == "When to start"
    assert by_name["slot"]["helper-text"] == "Within the window"


def test_choice_and_boolean_field_description_renders_as_a_text_caption_after_the_control():
    # A Dropdown/RadioButtonsGroup/CheckboxGroup/OptIn cannot hold ``helper-text`` (Meta), so a
    # field's second line on one draws as a sibling ``TextCaption`` immediately after the control —
    # the content is never dropped.
    schema = {
        "type": "object",
        "properties": {
            "tier": {"type": "string", "enum": ["g", "s"], "description": "Pick one tier"},
            "agree": {"type": "boolean", "description": "Read the terms first"},
        },
    }
    children = _screen_children(build_form_flow(schema)[0])
    types = [c["type"] for c in children if c["type"] != "Footer"]
    # Each control is immediately followed by its caption.
    assert types == ["RadioButtonsGroup", "TextCaption", "OptIn", "TextCaption"]
    captions = [c["text"] for c in children if c["type"] == "TextCaption"]
    assert captions == ["Pick one tier", "Read the terms first"]
    # The control carries no helper-text (Meta would reject it on these controls).
    assert "helper-text" not in next(c for c in children if c["type"] == "RadioButtonsGroup")


def test_textarea_field_description_renders_as_helper_text():
    # A ``control: textarea`` draws a TextArea, which takes ``helper-text`` like a TextInput.
    schema = {
        "type": "object",
        "properties": {"bio": {"type": "string", "control": "textarea", "description": "A few lines"}},
    }
    children = _screen_children(build_form_flow(schema)[0])
    area = next(c for c in children if c["type"] == "TextArea")
    assert area["helper-text"] == "A few lines"
    assert all(c["type"] != "TextCaption" for c in children)


def test_chips_field_description_renders_as_a_text_caption_after_the_control():
    # A ChipsSelector takes no ``helper-text``, so its field's second line is a sibling caption.
    schema = {
        "type": "object",
        "properties": {
            "pick": {"type": "string", "enum": ["a", "b", "c"], "control": "chips", "description": "Tap one"}
        },
    }
    children = _screen_children(build_form_flow(schema)[0])
    types = [c["type"] for c in children if c["type"] != "Footer"]
    assert types == ["ChipsSelector", "TextCaption"]
    assert children[1]["text"] == "Tap one"
    assert "helper-text" not in children[0]


def test_merged_range_pair_descriptions_render_as_captions_after_the_range_control():
    # A merged ``rangeStart`` pair draws ONE range CalendarPicker, so each end's second line is its
    # own caption after the control, START first; an end without one draws none.
    schema = _range_schema(description="The last day")
    schema["properties"]["start"]["description"] = "The first day"
    children = _screen_children(build_form_flow(schema)[0])
    types = [c["type"] for c in children if c["type"] != "Footer"]
    assert types == ["CalendarPicker", "TextCaption", "TextCaption"]
    assert [c["text"] for c in children if c["type"] == "TextCaption"] == ["The first day", "The last day"]
    assert "helper-text" not in children[0]

    only_end = _range_schema(description="The last day")
    children = _screen_children(build_form_flow(only_end)[0])
    assert [c["text"] for c in children if c["type"] == "TextCaption"] == ["The last day"]


def test_conditional_choice_field_caption_rides_inside_the_if():
    # A choice field shown by a ``visibleWhen`` carries its caption INSIDE the same If, so the
    # caption shows and hides with the control.
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string"},
            "tier": {
                "type": "string",
                "enum": ["g", "s"],
                "visibleWhen": {"field": "role", "equals": "admin"},
                "description": "Pick one tier",
            },
        },
    }
    children = _screen_children(build_form_flow(schema)[0])
    conditional = next(c for c in children if c.get("type") == "If")
    inner = [node["type"] for node in conditional["then"]]
    assert inner == ["RadioButtonsGroup", "TextCaption"]
    assert conditional["then"][1]["text"] == "Pick one tier"


def test_blank_field_description_draws_neither_helper_text_nor_caption():
    schema = {
        "type": "object",
        "properties": {
            "note": {"type": "string", "description": "   "},
            "tier": {"type": "string", "enum": ["g"], "description": ""},
        },
    }
    children = _screen_children(build_form_flow(schema)[0])
    assert all(c["type"] != "TextCaption" for c in children)
    assert "helper-text" not in next(c for c in children if c["type"] == "TextInput")


def test_option_description_rides_the_data_source_and_the_published_item_shape_is_stable():
    schema = {"type": "object", "properties": {"tier": {"type": "string", "enum": ["g"]}}}
    options = {
        "tier": [
            {"value": "g", "label": "Gold", "description": "2 hours, 50"},
            {"value": "s", "label": "Silver"},
        ]
    }
    data = build_flow_data(schema, {}, options)
    # The option carrying a second line gets a ``description`` item key; the one without omits it.
    assert data["tier__ds"] == [
        {"id": "g", "title": "Gold", "description": "2 hours, 50"},
        {"id": "s", "title": "Silver"},
    ]
    # The published Flow ALWAYS declares ``description`` on the data-source item type, so its shape
    # — and so its cache key — does not depend on a given send carrying option descriptions.
    screen = build_form_flow(schema, option_fields={"tier"})[0]["screens"][0]
    item_props = screen["data"]["tier__ds"]["items"]["properties"]
    assert set(item_props) == {"id", "title", "description"}


_CHIP_OPTIONS = {"pick": [{"value": "a", "label": "Gold", "description": "2-3 days"}, {"value": "b"}]}


def _chips_schema(enum: list[str]) -> dict:
    return {"type": "object", "properties": {"pick": {"type": "string", "enum": enum, "control": "chips"}}}


def test_chips_option_second_line_folds_onto_the_chip_title_and_declares_no_description():
    # A ChipsSelector item has no second-line slot, so the option's second line is folded onto the
    # chip title after an em dash, and the chips data-source declares only Meta's ``id``/``title``.
    schema = _chips_schema(["a", "b", "c"])
    assert build_flow_data(schema, {}, _CHIP_OPTIONS)["pick__ds"] == [
        {"id": "a", "title": "Gold \u2014 2-3 days"},
        {"id": "b", "title": "b"},
    ]
    screen = build_form_flow(schema, option_fields={"pick"})[0]["screens"][0]
    decl = screen["data"]["pick__ds"]
    assert set(decl["items"]["properties"]) == {"id", "title"}
    assert decl["__example__"] == [{"id": "a", "title": "a"}]


@pytest.mark.parametrize("count", [1, 21])
def test_degraded_chips_option_second_line_keeps_the_native_description(count: int):
    # A ``control: chips`` field outside Meta's 2..20 degrades to a radio/dropdown, which draws the
    # option's second line natively — the row keeps ``description`` and the item type declares it.
    schema = _chips_schema(["a", "b"] + [f"opt{n}" for n in range(count - 2)] if count > 2 else ["a"])
    assert build_flow_data(schema, {}, _CHIP_OPTIONS)["pick__ds"][0] == {
        "id": "a",
        "title": "Gold",
        "description": "2-3 days",
    }
    screen = build_form_flow(schema, option_fields={"pick"})[0]["screens"][0]
    assert set(screen["data"]["pick__ds"]["items"]["properties"]) == {"id", "title", "description"}


def test_option_description_over_meta_cap_is_refused_naming_the_property():
    # Meta caps a dropdown/radio/checkbox option description at 300 characters: a longer one is
    # refused at build naming the property and the option; a chip folds it with no documented cap.
    long_line = "d" * 301
    dropdown = {"type": "object", "properties": {"tier": {"type": "string", "enum": ["g"]}}}
    with pytest.raises(ChannelInputError, match="option 'g' description is 301 characters"):
        build_flow_data(dropdown, {}, {"tier": [{"value": "g", "label": "Gold", "description": long_line}]})
    folded = build_flow_data(
        _chips_schema(["a", "b", "c"]),
        {},
        {"pick": [{"value": "a", "label": "Gold", "description": long_line}, {"value": "b"}]},
    )
    assert folded["pick__ds"] == [{"id": "a", "title": f"Gold \u2014 {long_line}"}, {"id": "b", "title": "b"}]


@pytest.mark.parametrize("count", [1, 21])
def test_chips_per_send_option_list_outside_meta_bounds_is_refused_naming_the_property(count: int):
    # Meta's ChipsSelector draws 2..20 choices. A field drawn as one (its schema enum is within the
    # bound) whose send carries a per-send list of another length is refused, naming the property,
    # the count and the bound — never a ChipsSelector fed rows past Meta's limit.
    schema = _chips_schema(["a", "b", "c"])
    options = {"pick": [{"value": f"v{n}"} for n in range(count)]}
    with pytest.raises(ChannelInputError, match=rf"'pick'.*{count} per-send options.*2\.\.20"):
        build_flow_data(schema, {}, options)
    # The bounds themselves pass.
    for ok in (2, 20):
        rows = build_flow_data(schema, {}, {"pick": [{"value": f"v{n}"} for n in range(ok)]})["pick__ds"]
        assert len(rows) == ok


def _second_line_schema(prop: dict, description: str) -> dict:
    return {"type": "object", "properties": {"f": {**prop, "description": description}}}


_HELPER_TEXT_PROPS = [
    {"type": "string"},
    {"type": "string", "control": "textarea"},
    {"type": "string", "format": "date"},
    {"type": "string", "format": "date", "minDate": "2026-01-01"},
]
_CAPTION_PROPS = [
    {"type": "string", "enum": ["g", "s"]},
    {"type": "boolean"},
    {"type": "string", "enum": ["a", "b", "c"], "control": "chips"},
]


def test_field_second_line_over_meta_caps_is_refused_naming_the_property():
    # Meta caps a field's helper text at 80 characters and a caption at 409: a longer second line
    # is refused at build naming the property; exactly the cap passes.
    for prop in _HELPER_TEXT_PROPS:
        with pytest.raises(ChannelInputError, match=r"'f' description is 81 characters.*helper text at 80"):
            build_form_flow(_second_line_schema(prop, "h" * 81))
        build_form_flow(_second_line_schema(prop, "h" * 80))
    for prop in _CAPTION_PROPS:
        with pytest.raises(ChannelInputError, match=r"'f' description is 410 characters.*caption at 409"):
            build_form_flow(_second_line_schema(prop, "c" * 410))
        build_form_flow(_second_line_schema(prop, "c" * 409))
    for end in ("start", "end"):
        schema = _range_schema()
        schema["properties"][end]["description"] = "c" * 410
        with pytest.raises(ChannelInputError, match=rf"'{end}' description is 410 characters.*caption at 409"):
            build_form_flow(schema)
        schema["properties"][end]["description"] = "c" * 409
        build_form_flow(schema)
    # A merged range end draws its second line as a caption, so the 80-character helper-text cap of a
    # lone date field does not apply to it.
    schema = _range_schema(description="c" * 100)
    assert [c["type"] for c in _screen_children(build_form_flow(schema)[0])][:2] == ["CalendarPicker", "TextCaption"]


# -- component_names: the identifier-safe naming rule --------------------------


def test_component_names_keeps_an_already_safe_key_verbatim():
    assert component_names({"note": {}, "level_2": {}, "_x": {}}) == {"note": "note", "level_2": "level_2", "_x": "_x"}


def test_component_names_replaces_every_forbidden_character_with_underscore():
    # Every character outside [A-Za-z0-9_] becomes '_'; letters/digits are kept.
    assert component_names({"wamid.HBg=/status/4:language": {}}) == {
        "wamid.HBg=/status/4:language": "wamid_HBg__status_4_language"
    }


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        pytest.param("4score", "f_4score", id="leading-digit"),
        pytest.param("2.0", "f_2_0", id="leading-digit-after-sanitise"),
        pytest.param("=", "_", id="single-forbidden-becomes-underscore"),
        pytest.param("", "f_", id="empty"),
    ],
)
def test_component_names_prefixes_a_leading_digit_or_empty_result(key: str, expected: str):
    assert component_names({key: {}}) == {key: expected}


def test_component_names_disambiguates_collisions_in_schema_order():
    # Three distinct keys reduce to the same base 'a_b'; the first keeps it, the rest
    # take deterministic _2, _3 suffixes in schema order.
    mapping = component_names({"a.b": {}, "a_b": {}, "a/b": {}})
    assert mapping == {"a.b": "a_b", "a_b": "a_b_2", "a/b": "a_b_3"}


def test_component_names_never_emits_the_reserved_flow_token():
    # A key sanitising to 'flow_token' is disambiguated away from Meta's reserved key.
    assert component_names({"flow.token": {}}) == {"flow.token": "flow_token_2"}


# -- payload_labels: the human-readable completion-payload key rule ------------


def test_payload_labels_uses_the_title_else_the_property_key():
    labels = payload_labels({"start": {"type": "string", "title": "Start date"}, "note": {"type": "string"}})
    # Title when a string; the property key when there is none.
    assert labels == {"start": "Start date", "note": "note"}


def test_payload_labels_allows_spaces_punctuation_and_unicode():
    labels = payload_labels(
        {
            "level": {"type": "integer", "title": "Level"},
            "email": {"type": "string", "title": "E-mail"},
            "uni": {"type": "string", "title": "Ünïcödé"},
        }
    )
    assert labels == {"level": "Level", "email": "E-mail", "uni": "Ünïcödé"}


def test_payload_labels_disambiguates_colliding_labels_in_schema_order():
    # Two properties share a title; the first keeps it, the rest take deterministic _2, _3
    # suffixes in schema order — the same collision convention component_names uses.
    labels = payload_labels(
        {
            "a": {"type": "string", "title": "Name"},
            "b": {"type": "string", "title": "Name"},
            "c": {"type": "string", "title": "Name"},
        }
    )
    assert labels == {"a": "Name", "b": "Name_2", "c": "Name_3"}
    # Injective, so the reverse (label -> key) is lossless.
    assert len(set(labels.values())) == len(labels)


def test_payload_labels_disambiguates_a_title_equal_to_the_reserved_flow_token():
    # A property titled "flow_token" would otherwise key the completion payload with the exact
    # correlation token Meta injects into every reply (and the inbound decode strips); the reserved
    # guard bumps it to flow_token_2 — mirroring component_names — so no completion key clashes with it.
    labels = payload_labels({"when": {"type": "string", "title": "flow_token"}})
    assert labels == {"when": "flow_token_2"}


def test_terminal_completion_payload_is_keyed_by_labels_with_component_reference_values():
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "title": "Start date"},
            "a.b=/c/4:d": {"type": "integer", "title": "Level"},
        },
        "required": [],
    }
    flow_json, _ = build_form_flow(schema)
    footer = _screen_children(flow_json, 0)[-1]
    action = footer["on-click-action"]
    assert action["name"] == "complete"
    # Keys are the human-readable labels; values are the identifier-safe component references
    # (the odd property key never leaks into a reference).
    names = component_names(schema["properties"])
    assert action["payload"] == {
        "Start date": f"${{form.{names['start']}}}",
        "Level": f"${{form.{names['a.b=/c/4:d']}}}",
    }
    # Every wire name/data key/reference and the navigate-payload keys stay identifier-safe.
    _assert_only_identifier_safe_wire_names(flow_json)


# -- odd property names ride only identifier-safe wire names -------------------

_ODD_SCHEMA = {
    "type": "object",
    "properties": {
        "wamid.HBg=/status/4:language": {"type": "string", "title": "Language"},
        "a.b=/c/4:d": {"type": "integer", "title": "Count"},
        "a.b": {"type": "string", "title": "First"},
        "a_b": {"type": "boolean", "title": "Second"},
    },
    "required": ["wamid.HBg=/status/4:language"],
}


def test_odd_named_schema_round_trips_to_identifier_safe_component_names():
    mapping = component_names(_ODD_SCHEMA["properties"])
    assert mapping == {
        "wamid.HBg=/status/4:language": "wamid_HBg__status_4_language",
        "a.b=/c/4:d": "a_b__c_4_d",
        "a.b": "a_b",
        "a_b": "a_b_2",
    }
    # The component name a colliding pair shares is disambiguated, never duplicated.
    assert len(set(mapping.values())) == len(mapping)


def test_odd_named_flow_carries_only_identifier_safe_names_everywhere():
    # Every name, data key, reference and payload key in the emitted Flow is identifier-safe,
    # and no raw odd property key leaks into a wire name (labels aside, checked below).
    flow_json, _ = build_form_flow(_ODD_SCHEMA)
    _assert_only_identifier_safe_wire_names(flow_json)

    blob = json.dumps(flow_json)
    for raw_key in _ODD_SCHEMA["properties"]:
        if _IDENTIFIER_RE.match(raw_key):
            continue  # an already-safe key legitimately appears verbatim as its component name
        # A key carrying forbidden characters appears ONLY as a label value (its title
        # here), never as a component name, data key or reference.
        assert f'"name": "{raw_key}"' not in blob
        assert f"${{data.{raw_key}" not in blob
        assert f"${{form.{raw_key}" not in blob

    # The labels still carry the human-facing titles verbatim.
    controls = _controls(flow_json)
    assert [c["label"] for c in controls] == ["Language", "Count", "First", "Second"]


def test_odd_named_multi_page_flow_carries_only_identifier_safe_names():
    pages = [
        {
            "title": "One",
            "elements": [
                {"kind": "field", "name": "wamid.HBg=/status/4:language"},
                {"kind": "field", "name": "a.b=/c/4:d"},
            ],
        },
        {"title": "Two", "elements": [{"kind": "field", "name": "a.b"}, {"kind": "field", "name": "a_b"}]},
    ]
    flow_json, _ = build_form_flow(_ODD_SCHEMA, pages)
    _assert_only_identifier_safe_wire_names(flow_json)


def test_odd_named_flow_data_keys_match_the_flow_component_names():
    # build_flow_data emits the SAME identifier-safe data keys the published Flow declares.
    flow_json, _ = build_form_flow(_ODD_SCHEMA)
    data = build_flow_data(_ODD_SCHEMA, {"a.b=/c/4:d": 3, "a.b": "hi", "a_b": True}, {})

    declared_keys: set[str] = set()
    for screen in flow_json["screens"]:
        declared_keys.update(screen.get("data", {}).keys())

    assert set(data) <= declared_keys
    mapping = component_names(_ODD_SCHEMA["properties"])
    # The prefilled value rides under the odd field's component-named __init key.
    assert data[f"{mapping['a.b=/c/4:d']}__init"] == "3"
    assert data[f"{mapping['a.b']}__init"] == "hi"
    assert data[f"{mapping['a_b']}__init"] is True


# -- E: multiple choice (CheckboxGroup) + radio/dropdown threshold ----------------


def _field_by_name(flow_json: dict, name: str, index: int = 0) -> dict:
    return next(child for child in _controls(flow_json, index) if child.get("name") == name)


def test_array_of_strings_maps_to_checkbox_group_with_selection_bounds():
    schema = {
        "type": "object",
        "properties": {
            "tags": {
                "type": "array",
                "items": {"type": "string", "enum": ["a", "b", "c"]},
                "minItems": 1,
                "maxItems": 2,
            }
        },
        "required": ["tags"],
    }
    field = _controls(build_form_flow(schema)[0])[0]
    assert field == {
        "type": "CheckboxGroup",
        "name": "tags",
        "label": "tags",
        "required": True,
        "data-source": "${data.tags__ds}",
        "init-value": "${data.tags__init}",
        "min-selected-items": 1,
        "max-selected-items": 2,
        "error-message": "${data.tags__err}",
    }


def test_required_array_without_min_items_demands_at_least_one():
    schema = {
        "type": "object",
        "properties": {"tags": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}}},
        "required": ["tags"],
    }
    field = _controls(build_form_flow(schema)[0])[0]
    assert field["min-selected-items"] == 1
    assert "max-selected-items" not in field


def test_array_of_strings_via_per_send_options_is_a_checkbox_group():
    schema = {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}}}}
    field = _controls(build_form_flow(schema, option_fields={"tags"})[0])[0]
    assert field["type"] == "CheckboxGroup"


def test_array_of_strings_without_any_options_is_refused():
    schema = {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}}}}
    with pytest.raises(ChannelInputError, match="CheckboxGroup"):
        build_form_flow(schema)


def test_array_of_non_strings_is_refused():
    schema = {"type": "object", "properties": {"nums": {"type": "array", "items": {"type": "integer"}}}}
    with pytest.raises(ChannelInputError, match="unsupported schema type"):
        build_form_flow(schema)


def test_checkbox_group_data_source_and_init_are_array_shaped():
    schema = {
        "type": "object",
        "properties": {"tags": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}}},
    }
    data = build_flow_data(schema, {"tags": ["a"]}, {})
    assert data["tags__init"] == ["a"]
    assert data["tags__ds"] == [{"id": "a", "title": "a"}, {"id": "b", "title": "b"}]


def test_array_prefill_defaults_to_empty_list():
    schema = {
        "type": "object",
        "properties": {"tags": {"type": "array", "items": {"type": "string", "enum": ["a"]}}},
    }
    assert build_flow_data(schema, {}, {})["tags__init"] == []


def test_per_send_options_on_array_field_populate_the_data_source():
    from tai42_contract.interactions.models import FormOption  # noqa: F401  (shape documented inline)

    schema = {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}}}}
    data = build_flow_data(schema, {}, {"tags": [{"value": "x", "label": "X"}]})
    assert data["tags__ds"] == [{"id": "x", "title": "X"}]


# -- C: date constraints (CalendarPicker) -----------------------------------------


def test_constrained_date_renders_a_bounded_calendar_picker():
    schema = {
        "type": "object",
        "properties": {
            "when": {
                "type": "string",
                "format": "date",
                "minDate": "2026-01-01",
                "maxDate": "2026-12-31",
                "unavailableDates": ["2026-07-04", "saturday", "sunday"],
            }
        },
        "required": ["when"],
    }
    flow_json, _ = build_form_flow(schema)
    field = _controls(flow_json)[0]
    assert field["type"] == "CalendarPicker"
    assert field["mode"] == "single"
    assert field["required"] is True
    # The bounds bind the send's data; which bounds the field has is the Flow's.
    assert field["min-date"] == "${data.when__min}"
    assert field["max-date"] == "${data.when__max}"
    assert field["unavailable-dates"] == "${data.when__unavailable}"
    assert field["include-days"] == "${data.when__days}"
    assert field["init-value"] == "${data.when__init}"
    data = build_flow_data(schema, {}, {})
    assert data["when__min"] == "2026-01-01"
    assert data["when__max"] == "2026-12-31"
    assert data["when__unavailable"] == ["2026-07-04"]
    # Excluded weekdays are dropped from include-days (the days that stay selectable).
    assert data["when__days"] == ["Mon", "Tue", "Wed", "Thu", "Fri"]


def _range_schema(**end_extra: object) -> dict:
    return {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date", "title": "From"},
            "end": {"type": "string", "format": "date", "rangeStart": "start", "title": "To", **end_extra},
        },
        "required": ["start", "end"],
    }


def test_same_page_range_pair_merges_into_one_range_calendar_picker():
    # A ``rangeStart`` pair on one page, same (absent) visibleWhen, no sibling dependant: ONE
    # range-mode CalendarPicker at the START's position; the END emits no control of its own.
    schema = _range_schema(minDays=3, maxDays=7)
    flow_json, _ = build_form_flow(schema)

    controls = _controls(flow_json)
    assert len(controls) == 1
    picker = controls[0]
    assert picker["type"] == "CalendarPicker"
    assert picker["name"] == "start"
    assert picker["mode"] == "range"
    # The two ends carry their own titles and required flags as the paired objects Meta's range takes.
    assert picker["label"] == {"start-date": "From", "end-date": "To"}
    assert picker["required"] == {"start-date": True, "end-date": True}
    assert picker["init-value"] == "${data.start__init}"
    # Meta counts the DIFFERENCE between the two dates; the platform span is the inclusive count.
    assert picker["min-days"] == 2
    assert picker["max-days"] == 6
    # One completion entry, under the START's label, carrying the range object; the END contributes none.
    footer = _screen_children(flow_json)[-1]
    assert set(footer["on-click-action"]["payload"]) == {"From"}
    assert footer["on-click-action"]["payload"]["From"] == "${form.start}"


def test_merged_range_bounds_are_never_looser_than_either_field():
    schema = {
        "type": "object",
        "properties": {
            "start": {
                "type": "string",
                "format": "date",
                "minDate": "2026-01-01",
                "maxDate": "2026-06-30",
                "unavailableDates": ["2026-02-02", "saturday"],
            },
            "end": {
                "type": "string",
                "format": "date",
                "rangeStart": "start",
                "minDate": "2026-02-01",
                "maxDate": "2026-12-31",
                "unavailableDates": ["2026-03-03", "sunday"],
                "minDays": 3,
                "maxDays": 7,
            },
        },
        "required": ["start", "end"],
    }
    picker = _controls(build_form_flow(schema)[0])[0]
    # The one range control binds the START's carriers; the span stays literal.
    assert picker["min-date"] == "${data.start__min}"
    assert picker["max-date"] == "${data.start__max}"
    assert picker["unavailable-dates"] == "${data.start__unavailable}"
    assert picker["include-days"] == "${data.start__days}"
    assert picker["min-days"] == 2
    assert picker["max-days"] == 6
    data = build_flow_data(schema, {}, {})
    assert data["start__min"] == "2026-02-01"  # the LATER minDate
    assert data["start__max"] == "2026-06-30"  # the EARLIER maxDate
    assert set(data["start__unavailable"]) == {"2026-02-02", "2026-03-03"}  # the UNION
    # Both Saturday and Sunday are excluded (union), so include-days keeps Mon..Fri.
    assert data["start__days"] == ["Mon", "Tue", "Wed", "Thu", "Fri"]


def test_range_pair_with_a_sibling_visible_when_on_an_end_draws_two_date_controls():
    # Folded tightening: a sibling whose visibleWhen names either end would read the merged control's
    # OBJECT value as a scalar, so the pair is NOT merged — it draws as two date controls and the
    # sibling's conditional reference resolves against the scalar START control.
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start"},
            "note": {"type": "string", "visibleWhen": {"field": "start", "notEmpty": True}},
        },
        "required": ["start", "end"],
    }
    flow_json, _ = build_form_flow(schema)
    start = _field_by_name(flow_json, "start")
    end = _field_by_name(flow_json, "end")
    # Two separate single-mode date controls, not one range picker.
    assert (start["type"], start["mode"]) == ("CalendarPicker", "single")
    assert end["type"] == "CalendarPicker"
    assert end.get("mode") != "range"
    # The conditional note gates on the scalar START control's form value, not an object.
    note_if = next(child for child in _screen_children(flow_json) if child.get("type") == "If")
    assert note_if["condition"] == "${form.start} != ''"


def test_range_pair_with_a_multi_value_visible_when_draws_two_date_controls():
    # A shared multi-value ``in`` predicate splits a control into per-value cases, which the one
    # range control's single object value cannot express — so the pair draws as two date controls.
    predicate = {"field": "mode", "in": ["x", "y"]}
    schema = {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["x", "y"]},
            "start": {"type": "string", "format": "date", "visibleWhen": predicate},
            "end": {"type": "string", "format": "date", "rangeStart": "start", "visibleWhen": predicate},
        },
    }
    pages = [
        {
            "title": "P",
            "elements": [
                {"kind": "field", "name": "mode"},
                {"kind": "field", "name": "start"},
                {"kind": "field", "name": "end"},
            ],
        }
    ]
    flow_json, _ = build_form_flow(schema, pages)

    # The split fields are wrapped in per-value ``If`` nodes; collect every control type and mode.
    types: list[str] = []
    modes: list[str] = []

    def _walk(node: object) -> None:
        if isinstance(node, dict):
            ctype = node.get("type")
            if isinstance(ctype, str) and ctype != "If" and isinstance(node.get("name"), str):
                types.append(ctype)
                if isinstance(node.get("mode"), str):
                    modes.append(node["mode"])
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(flow_json["screens"][0]["layout"]["children"])
    # Two separate single-mode date controls, never a merged range picker.
    assert types.count("CalendarPicker") >= 2
    assert "range" not in modes


def test_range_pair_on_different_pages_draws_two_date_controls():
    schema = _range_schema()
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "start"}]},
        {"title": "Second", "elements": [{"kind": "field", "name": "end"}]},
    ]
    flow_json, _ = build_form_flow(schema, pages)
    assert _field_by_name(flow_json, "start", 0)["mode"] == "single"
    assert _field_by_name(flow_json, "end", 1)["mode"] == "single"


def test_range_pair_with_a_review_page_draws_two_date_controls():
    # A review page reads each field's scalar ``__val`` back into a text line; a merged range
    # START's ``__val`` would be the range OBJECT, which Meta's text interpolation cannot render.
    # So the pair does NOT merge when the form has a review page — each end draws as its own scalar
    # date control whose ``__val`` the readback renders correctly (the documented degrade).
    schema = _range_schema()
    pages = [
        {
            "title": "Dates",
            "elements": [{"kind": "field", "name": "start"}, {"kind": "field", "name": "end"}],
            "kind": "input",
        },
        {"title": "Review", "elements": [], "kind": "review"},
    ]
    flow_json, _ = build_form_flow(schema, pages)
    start = _field_by_name(flow_json, "start", 0)
    end = _field_by_name(flow_json, "end", 0)
    # Two separate single-mode date controls, not one range picker.
    assert (start["type"], start["mode"]) == ("CalendarPicker", "single")
    assert end["type"] == "CalendarPicker"
    assert end.get("mode") != "range"
    # The review readback references each field's own scalar carrier — never a range object.
    review_children = _screen_children(flow_json, 1)
    texts = [child["text"] for child in review_children if child["type"] == "TextBody"]
    assert "`'From: ' ${data.start__val}`" in texts
    assert "`'To: ' ${data.end__val}`" in texts


def _timed_range_schema(*, times_first: bool = False) -> dict:
    # A range with a time on each end, the times declared last in the schema (else first, END time first).
    schema = _range_schema()
    times = {
        "start_time": {"type": "string", "format": "time", "title": "From time", "timeOf": "start"},
        "end_time": {"type": "string", "format": "time", "title": "To time", "timeOf": "end"},
    }
    if times_first:
        schema["properties"] = {
            "end_time": times["end_time"],
            "start_time": times["start_time"],
            **schema["properties"],
        }
    else:
        schema["properties"].update(times)
    return schema


def _input_names(flow_json: dict, index: int = 0) -> list[str]:
    return [control["name"] for control in _controls(flow_json, index) if "name" in control]


@pytest.mark.parametrize("times_first", [False, True])
def test_a_merged_range_picker_is_followed_by_the_start_time_then_the_end_time(times_first: bool):
    flow_json, _ = build_form_flow(_timed_range_schema(times_first=times_first))
    assert _input_names(flow_json) == ["start", "start_time", "end_time"]
    picker = _field_by_name(flow_json, "start")
    assert (picker["type"], picker["mode"]) == ("CalendarPicker", "range")
    assert _field_by_name(flow_json, "start_time")["type"] == "TextInput"
    assert _field_by_name(flow_json, "end_time")["type"] == "TextInput"


def test_a_merged_range_end_time_follows_the_start_time_when_a_field_sits_between_the_ends():
    # ``note`` is declared between the two ends: the end's time still draws after the picker,
    # right after the start's time, and ``note`` comes after both times.
    schema = _range_schema()
    schema["properties"] = {
        "start": schema["properties"]["start"],
        "note": {"type": "string", "title": "Note"},
        "end": schema["properties"]["end"],
        "start_time": {"type": "string", "format": "time", "title": "From time", "timeOf": "start"},
        "end_time": {"type": "string", "format": "time", "title": "To time", "timeOf": "end"},
    }
    flow_json, _ = build_form_flow(schema)
    assert _input_names(flow_json) == ["start", "start_time", "end_time", "note"]


@pytest.mark.parametrize("paged", [False, True])
def test_a_merged_range_whose_end_is_declared_first_draws_each_control_once(paged: bool):
    schema = _range_schema()
    dates = schema["properties"]
    schema["properties"] = {
        "before": {"type": "string", "title": "Before"},
        "end": dates["end"],
        "end_time": {"type": "string", "format": "time", "title": "To time", "timeOf": "end"},
        "note": {"type": "string", "title": "Note"},
        "start": dates["start"],
        "start_time": {"type": "string", "format": "time", "title": "From time", "timeOf": "start"},
        "after": {"type": "string", "title": "After"},
    }
    pages = None
    if paged:
        elements: list[dict] = [{"kind": "field", "name": name} for name in schema["properties"]]
        elements.insert(3, {"kind": "heading", "text": "Between"})
        pages = [{"title": "Dates", "elements": elements, "kind": "input"}]
    flow_json, _ = build_form_flow(schema, pages)
    assert _input_names(flow_json) == ["before", "note", "start", "start_time", "end_time", "after"]


def test_a_timed_range_with_a_review_page_draws_and_reads_back_each_time_after_its_date():
    pages = [
        {
            "title": "Dates",
            "elements": [
                {"kind": "field", "name": "start"},
                {"kind": "field", "name": "end"},
                {"kind": "field", "name": "start_time"},
                {"kind": "field", "name": "end_time"},
            ],
            "kind": "input",
        },
        {"title": "Review", "elements": [], "kind": "review"},
    ]
    flow_json, _ = build_form_flow(_timed_range_schema(), pages)
    # No pair merges on a form with a review page: two date pickers, each followed by its time.
    assert _input_names(flow_json) == ["start", "start_time", "end", "end_time"]
    assert _field_by_name(flow_json, "end")["type"] == "CalendarPicker"
    texts = [child["text"] for child in _screen_children(flow_json, 1) if child["type"] == "TextBody"]
    readback = [text for text in texts if "__val}" in text]
    assert readback == [
        "`'From: ' ${data.start__val}`",
        "`'From time: ' ${data.start_time__val}`",
        "`'To: ' ${data.end__val}`",
        "`'To time: ' ${data.end_time__val}`",
    ]


def test_merged_range_build_flow_data_emits_the_object_init_and_no_end_init():
    schema = _range_schema()
    data = build_flow_data(schema, {"start": "2026-05-01", "end": "2026-05-04"}, {})
    assert data["start__init"] == {"start-date": "2026-05-01", "end-date": "2026-05-04"}
    assert "end__init" not in data


def test_merged_range_build_flow_data_empty_object_when_unprefilled():
    schema = _range_schema()
    data = build_flow_data(schema, {}, {})
    assert data["start__init"] == {"start-date": "", "end-date": ""}
    assert "end__init" not in data


# -- D: display blocks + review screen --------------------------------------------


def _drawn(flow_json: dict, index: int = 0) -> list[str]:
    # A screen's children in order: a control by its name, a display component by its text or alt.
    return [
        child.get("name") or child.get("text") or child.get("alt-text") or child["type"]
        for child in _screen_children(flow_json, index)
    ]


def _field(name: str) -> dict:
    return {"kind": "field", "name": name}


def test_display_elements_render_in_their_place_among_the_inputs():
    schema = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}}
    pages = [
        {
            "title": "Form",
            "kind": "input",
            "elements": [
                {"kind": "heading", "text": "Welcome"},
                _field("a"),
                {"kind": "body", "text": "Between"},
                _field("b"),
                {"kind": "image", "src": "BASE64DATA", "alt": "a logo"},
            ],
        }
    ]
    children = _screen_children(build_form_flow(schema, pages)[0])
    assert children[0] == {"type": "TextHeading", "text": "Welcome"}
    assert children[1]["name"] == "a"
    assert children[2] == {"type": "TextBody", "text": "Between"}
    assert children[3]["name"] == "b"
    assert children[4] == {"type": "Image", "src": "BASE64DATA", "alt-text": "a logo"}
    assert children[5]["type"] == "Footer"


def test_a_display_element_between_a_date_and_its_time_draws_after_the_time():
    # A review page keeps the pair unmerged, so each time draws as its own control after its date.
    pages = [
        {
            "title": "Dates",
            "kind": "input",
            "elements": [
                _field("start"),
                {"kind": "body", "text": "Between"},
                _field("start_time"),
                _field("end"),
                _field("end_time"),
            ],
        },
        {"title": "Review", "kind": "review", "elements": [{"kind": "body", "text": "Check"}]},
    ]
    flow_json, _ = build_form_flow(_timed_range_schema(), pages)
    assert _drawn(flow_json)[:5] == ["start", "start_time", "Between", "end", "end_time"]


def test_a_display_element_between_a_merged_ranges_ends_draws_after_the_merged_picker():
    pages = [
        {
            "title": "Dates",
            "kind": "input",
            "elements": [_field("start"), {"kind": "body", "text": "Between"}, _field("end")],
        }
    ]
    flow_json, _ = build_form_flow(_range_schema(), pages)
    assert _drawn(flow_json) == ["start", "Between", "Footer"]
    assert _field_by_name(flow_json, "start")["mode"] == "range"


def test_a_display_element_between_a_merged_timed_ranges_ends_draws_after_both_times():
    elements = [
        _field("start"),
        {"kind": "body", "text": "Between"},
        _field("start_time"),
        _field("end"),
        _field("end_time"),
    ]
    flow_json, _ = build_form_flow(_timed_range_schema(), [{"title": "Dates", "kind": "input", "elements": elements}])
    assert _drawn(flow_json) == ["start", "start_time", "end_time", "Between", "Footer"]


def test_a_review_page_draws_its_display_elements_then_the_readback():
    schema = {"type": "object", "properties": {"a": {"type": "string", "title": "A"}}}
    pages = [
        {"title": "Fill", "kind": "input", "elements": [_field("a")]},
        {
            "title": "Review",
            "kind": "review",
            "elements": [{"kind": "heading", "text": "Look"}, {"kind": "body", "text": "Sure?"}],
        },
    ]
    flow_json, _ = build_form_flow(schema, pages)
    assert _drawn(flow_json, 1)[:3] == ["Look", "Sure?", "`'A: ' ${data.a__val}`"]


def test_display_slot_reads_dynamic_data_and_declares_its_key():
    schema = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}
    pages = [
        {
            "title": "Form",
            "elements": [{"kind": "body", "slot": "total"}, {"kind": "field", "name": "note"}],
            "kind": "input",
        }
    ]
    flow_json, _ = build_form_flow(schema, pages)
    body = _screen_children(flow_json)[0]
    assert body == {"type": "TextBody", "text": "${data.slot_total}"}
    assert flow_json["screens"][0]["data"]["slot_total"] == {"type": "string", "__example__": ""}


def test_send_data_starts_each_slot_as_its_blocks_own_content():
    # A slot's start value is its block's own ``text`` (heading/body) or ``src`` (image), "" when it
    # carries none.
    schema = {"type": "object", "properties": {"ratio": {"type": "string"}}}
    pages = [
        {
            "title": "Form",
            "elements": [
                {"kind": "heading", "slot": "head", "text": "Total: 0"},
                {"kind": "image", "slot": "pic", "src": "aW1hZ2U=", "alt": "Chart"},
                {"kind": "body", "slot": "bare"},
                {"kind": "field", "name": "ratio"},
            ],
            "kind": "input",
        }
    ]
    data = build_flow_data(schema, None, None, pages)
    assert data["slot_head"] == "Total: 0"
    assert data["slot_pic"] == "aW1hZ2U="
    assert data["slot_bare"] == ""


_STATIC_SLOT_SCHEMA = {
    "type": "object",
    "properties": {"ratio": {"type": "string"}, "color": {"type": "string"}, "size": {"type": "string"}},
}
_STATIC_SLOT_PAGES = [
    {"title": "One", "elements": [{"kind": "field", "name": "ratio"}], "kind": "input"},
    {
        "title": "Two",
        "elements": [{"kind": "body", "slot": "mid"}, {"kind": "field", "name": "color"}],
        "kind": "input",
    },
    {
        "title": "Three",
        "elements": [{"kind": "body", "slot": "total", "text": "Total: 0"}, {"kind": "field", "name": "size"}],
        "kind": "input",
    },
]


def test_static_form_forwards_a_later_pages_slot_start_value_from_the_entry_data():
    # A static form has no data endpoint: a later page's slot reaches its screen the way a later
    # field's carriers do — the entry screen declares it, the send injects its start value there, and
    # each step's navigate payload forwards it to the screens after.
    assert not form_needs_endpoint(_STATIC_SLOT_SCHEMA, _STATIC_SLOT_PAGES)
    flow_json, _ = build_form_flow(_STATIC_SLOT_SCHEMA, _STATIC_SLOT_PAGES)
    screens = flow_json["screens"]
    string_decl = {"type": "string", "__example__": ""}
    assert screens[0]["data"]["slot_mid"] == string_decl
    assert screens[0]["data"]["slot_total"] == string_decl
    assert screens[1]["data"]["slot_total"] == string_decl
    first_forward = screens[0]["layout"]["children"][-1]["on-click-action"]["payload"]
    second_forward = screens[1]["layout"]["children"][-1]["on-click-action"]["payload"]
    assert first_forward["slot_mid"] == "${data.slot_mid}"
    assert first_forward["slot_total"] == "${data.slot_total}"
    assert second_forward["slot_total"] == "${data.slot_total}"
    # A screen forwards only the slots of the screens after it.
    assert "slot_mid" not in second_forward
    data = build_flow_data(_STATIC_SLOT_SCHEMA, None, None, _STATIC_SLOT_PAGES)
    assert data["slot_mid"] == ""
    assert data["slot_total"] == "Total: 0"


def test_slot_start_value_is_send_data_never_part_of_the_published_flow():
    # The published Flow declares a slot as a string read from ``${data.<key>}`` whether or not its
    # block carries content of its own; the start value rides the per-send data only.
    schema = {"type": "object", "properties": {"ratio": {"type": "string"}}}

    def pages(block: dict) -> list[dict]:
        return [{"title": "Form", "elements": [block, {"kind": "field", "name": "ratio"}], "kind": "input"}]

    with_text, _ = build_form_flow(schema, pages({"kind": "body", "slot": "total", "text": "Total: 0"}))
    without_text, _ = build_form_flow(schema, pages({"kind": "body", "slot": "total"}))
    assert with_text == without_text
    assert _screen_children(with_text)[0] == {"type": "TextBody", "text": "${data.slot_total}"}
    assert with_text["screens"][0]["data"]["slot_total"] == {"type": "string", "__example__": ""}


def test_form_flow_key_ignores_a_slotted_blocks_own_content_and_folds_a_static_blocks():
    # A slotted block's own content is send data, so forms that differ only in it share one
    # published Flow; a static block's content is Flow JSON, so it keys a different one.
    schema = {"type": "object", "properties": {"ratio": {"type": "string"}}}

    def pages(*blocks: dict) -> list[dict]:
        return [{"title": "Form", "elements": [*blocks, {"kind": "field", "name": "ratio"}], "kind": "input"}]

    _, total_zero = build_form_flow(schema, pages({"kind": "body", "slot": "total", "text": "Total: 0"}))
    _, total_twelve = build_form_flow(schema, pages({"kind": "body", "slot": "total", "text": "Total: 12"}))
    assert total_zero == total_twelve
    _, image_one = build_form_flow(schema, pages({"kind": "image", "slot": "chart", "src": "aW1hZ2Ux"}))
    _, image_two = build_form_flow(schema, pages({"kind": "image", "slot": "chart", "src": "aW1hZ2Uy"}))
    assert image_one == image_two
    _, static_zero = build_form_flow(schema, pages({"kind": "body", "text": "Total: 0"}))
    _, static_twelve = build_form_flow(schema, pages({"kind": "body", "text": "Total: 12"}))
    assert static_zero != static_twelve


def test_review_page_renders_a_readback_of_every_field():
    schema = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}}
    pages = [
        {
            "title": "Fill",
            "elements": [{"kind": "field", "name": "a"}, {"kind": "field", "name": "b"}],
            "kind": "input",
        },
        {"title": "Review", "elements": [{"kind": "heading", "text": "Please review"}], "kind": "review"},
    ]
    flow_json, _ = build_form_flow(schema, pages)
    review_children = _screen_children(flow_json, 1)
    assert review_children[0] == {"type": "TextHeading", "text": "Please review"}
    # A readback TextBody per field, interpolating its collected value.
    texts = [child["text"] for child in review_children if child["type"] == "TextBody"]
    assert "`'a: ' ${data.a__val}`" in texts
    assert "`'b: ' ${data.b__val}`" in texts
    assert review_children[-1]["on-click-action"]["name"] == "complete"


_TWO_NAMED = {"type": "string", "oneOf": [{"const": "a", "title": "Ann"}, {"const": "b", "title": "Bob"}]}
_REVIEW_CHOICES = {
    "a sent list": ({"type": "string"}, "Dropdown", {"pick"}),
    "several named picks": ({"type": "array", "items": _TWO_NAMED}, "CheckboxGroup", set()),
    "several picks of a sent list": ({"type": "array", "items": {"type": "string"}}, "CheckboxGroup", {"pick"}),
    "named chips": ({**_TWO_NAMED, "control": "chips"}, "ChipsSelector", set()),
}


@pytest.mark.parametrize(("prop", "drawn", "option_fields"), _REVIEW_CHOICES.values(), ids=list(_REVIEW_CHOICES))
def test_a_review_page_draws_a_choice_no_text_can_name_as_its_own_control_disabled(prop, drawn, option_fields):
    schema = {
        "type": "object",
        "properties": {"pick": {**prop, "title": "Pick"}, "note": {"type": "string"}},
        "required": ["pick"],
    }
    pages = [
        {"title": "Pick", "kind": "input", "elements": [_field("pick")]},
        {"title": "Note", "kind": "input", "elements": [_field("note")]},
        {"title": "Review", "kind": "review", "elements": []},
    ]
    flow_json, _ = build_form_flow(schema, pages, option_fields)
    first, second, review = flow_json["screens"]
    control = _screen_children(flow_json, 2)[0]
    assert control["type"] == drawn
    assert {key: control[key] for key in ("name", "label", "required", "data-source", "init-value", "enabled")} == {
        "name": "pick",
        "label": "Pick",
        "required": False,
        "data-source": "${data.pick__ds}",
        "init-value": "${data.pick__val}",
        "enabled": False,
    }
    assert _screen_children(flow_json, 2)[1] == {"type": "TextBody", "text": "`'note: ' ${data.note__val}`"}
    # The list reaches the review through every screen between, declared where it is read.
    for screen in (first, second):
        assert screen["layout"]["children"][-1]["on-click-action"]["payload"]["pick__ds"] == "${data.pick__ds}"
        assert "pick__ds" in screen["data"]
    assert review["data"]["pick__ds"] == first["data"]["pick__ds"]
    assert review["data"]["pick__val"]["type"] == first["data"]["pick__init"]["type"]
    _assert_only_identifier_safe_wire_names(flow_json)


def test_a_list_is_carried_past_its_own_screen_only_for_a_review_page():
    schema = {"type": "object", "properties": {"pick": {"type": "string", "enum": ["a"]}, "note": {"type": "string"}}}
    pages = [
        {"title": "Pick", "kind": "input", "elements": [_field("pick")]},
        {"title": "Note", "kind": "input", "elements": [_field("note")]},
    ]
    flow_json, _ = build_form_flow(schema, pages)
    assert "pick__ds" not in flow_json["screens"][1]["data"]
    assert "pick__ds" not in _screen_children(flow_json, 0)[-1]["on-click-action"]["payload"]


@pytest.mark.parametrize(
    ("label", "fixed"),
    [
        ("הערה", "'הערה: '"),
        ("Ana's note", r"'Ana\'s note: '"),
        ("The `code`", r"'The \`code\`: '"),
        (r"C:\notes", r"'C:\\notes: '"),
        ("Price ($)", "'Price ($): '"),
        ("Key ${data.other}", "'Key $' '{data.other}: '"),
    ],
)
def test_a_review_line_joins_its_label_and_its_value_as_one_expression(label: str, fixed: str):
    schema = {"type": "object", "properties": {"note": {"type": "string", "title": label}, "ok": {"type": "boolean"}}}
    pages = [
        {"title": "One", "kind": "input", "elements": [_field("note"), _field("ok")]},
        {"title": "Look", "kind": "review", "elements": []},
    ]
    flow_json, _ = build_form_flow(schema, pages)
    line, answered = _screen_children(flow_json, 1)[:2]
    assert line == {"type": "TextBody", "text": f"`{fixed} ${{data.note__val}}`"}
    assert answered["then"] == [{"type": "TextBody", "text": "ok: Yes"}]


def test_a_review_lines_cap_counts_the_whole_expression():
    pages = [
        {"title": "One", "kind": "input", "elements": [_field("note")]},
        {"title": "Look", "kind": "review", "elements": []},
    ]
    schema = {"type": "object", "properties": {"note": {"type": "string", "title": "'" * 2036}}}
    # Each quote of the label is two characters of the expression.
    build_form_flow(schema, pages)
    schema["properties"]["note"]["title"] += "'"
    with pytest.raises(ChannelInputError, match="review readback line is 4098 characters"):
        build_form_flow(schema, pages)


@pytest.mark.parametrize(
    ("before", "after", "read_back"),
    [
        (["note", "pick"], ["ok", "more", "last"], ["note", "pick"]),
        (["note", "pick", "ok", "more", "last"], [], ["note", "pick", "ok", "more", "last"]),
        ([], ["note", "pick", "ok", "more", "last"], []),
    ],
    ids=["between two input pages", "last", "first"],
)
def test_a_review_page_reads_back_the_fields_of_the_pages_before_it(
    before: list[str], after: list[str], read_back: list[str]
):
    choice = {"type": "string", "enum": ["a", "b"]}
    text, boolean = {"type": "string"}, {"type": "boolean"}
    schema = {
        "type": "object",
        "properties": {"note": text, "pick": choice, "ok": boolean, "more": choice, "last": text},
    }
    pages = [
        {"title": title, "kind": "input", "elements": [_field(name) for name in names]}
        for title, names in (("One", before), ("Two", after))
        if names
    ]
    at = 1 if before else 0
    pages.insert(at, {"title": "Look", "kind": "review", "elements": []})
    flow_json, _ = build_form_flow(schema, pages)
    drawn = json.dumps(_screen_children(flow_json, at)[:-1])
    assert re.findall(r"\$\{data\.(\w+)__val\}", drawn) == read_back
    for screen in flow_json["screens"]:
        assert set(re.findall(r"\$\{data\.(\w+)\}", json.dumps(screen["layout"]))) <= set(screen["data"])


def test_a_review_page_of_more_components_than_a_screen_holds_is_refused_by_name():
    def built(count: int) -> dict:
        names = [f"f{index}" for index in range(count)]
        schema = {"type": "object", "properties": {name: {"type": "string", "enum": ["a", "b"]} for name in names}}
        half = count // 2
        pages = [
            {"title": "One", "kind": "input", "elements": [_field(name) for name in names[:half]]},
            {"title": "Two", "kind": "input", "elements": [_field(name) for name in names[half:]]},
            {"title": "Look", "kind": "review", "elements": []},
        ]
        return build_form_flow(schema, pages)[0]

    assert len(_screen_children(built(49), 2)) == 50
    with pytest.raises(ChannelInputError, match=r"form page 'Look': the review draws 51 components.*at most 50"):
        built(50)


# -- B: conditional (visibleWhen -> If) -------------------------------------------


def test_visible_when_equals_wraps_the_control_in_an_if():
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string"},
            "detail": {"type": "string", "visibleWhen": {"field": "role", "equals": "admin"}},
        },
    }
    children = _screen_children(build_form_flow(schema)[0])
    conditional = next(child for child in children if child.get("type") == "If")
    assert conditional["condition"] == "${form.role} == ${data.detail__when_0}"
    assert conditional["then"][0]["name"] == "detail"


@pytest.mark.parametrize("value", ["Ana's", "C:\\dir", "a `b`", 'say "hi"', "${form.role}"])
def test_visible_when_compares_with_a_data_entry_holding_the_value_as_it_stands(value: str):
    # Every value goes one way: its characters never enter the expression, whose text is the same for all.
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string", "enum": [value, "Ben"]},
            "detail": {"type": "string", "visibleWhen": {"field": "role", "equals": value}},
        },
    }
    screen = build_form_flow(schema)[0]["screens"][0]
    conditional = next(child for child in screen["layout"]["children"] if child.get("type") == "If")
    assert conditional["condition"] == "${form.role} == ${data.detail__when_0}"
    assert screen["data"]["detail__when_0"] == {"type": "string", "__example__": ""}
    assert build_flow_data(schema, {}, None)["detail__when_0"] == value


def test_a_later_screens_compared_values_ride_the_navigate_payload_to_it_and_no_further():
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string"},
            "detail": {"type": "string", "visibleWhen": {"field": "role", "equals": "Ana's"}},
            "note": {"type": "string"},
        },
    }
    pages = [
        {"title": name, "elements": [{"kind": "field", "name": name}], "kind": "input"} for name in schema["properties"]
    ]
    first, second, third = build_form_flow(schema, pages)[0]["screens"]
    assert "detail__when_0" in first["data"]
    assert first["layout"]["children"][-1]["on-click-action"]["payload"]["detail__when_0"] == "${data.detail__when_0}"
    assert "detail__when_0" in second["data"]
    assert "detail__when_0" not in second["layout"]["children"][-1]["on-click-action"]["payload"]
    assert "detail__when_0" not in third["data"]


def test_a_condition_on_a_field_the_form_lacks_carries_no_compared_value():
    schema = {
        "type": "object",
        "properties": {"detail": {"type": "string", "visibleWhen": {"field": "gone", "equals": "x"}}},
    }
    assert set(build_form_flow(schema)[0]["screens"][0]["data"]) == set(build_flow_data(schema, {}, None))
    assert "detail__when_0" not in build_flow_data(schema, {}, None)


def test_visible_when_in_renders_sibling_ifs_per_value_never_an_or():
    # Meta refuses ``A == 'x' || A == 'y'`` ("Wrong positioning of operator '||'"). A field shown for
    # several values renders one ``If`` per value, each holding its own uniquely-named control.
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string"},
            "detail": {"type": "string", "visibleWhen": {"field": "role", "in": ["a", "b"]}},
        },
    }
    flow_json = build_form_flow(schema)[0]
    assert "||" not in json.dumps(flow_json)
    ifs = [c for c in _screen_children(flow_json) if c.get("type") == "If"]
    assert [c["condition"] for c in ifs] == [
        "${form.role} == ${data.detail__when_0}",
        "${form.role} == ${data.detail__when_1}",
    ]
    assert [c["then"][0]["name"] for c in ifs] == ["detail__0", "detail__1"]
    _assert_only_identifier_safe_wire_names(flow_json)


def _action_payloads(node: object) -> list[dict]:
    # Every action payload in a Flow JSON subtree (footers and reacting controls).
    found: list[dict] = []
    if isinstance(node, list):
        for item in node:
            found.extend(_action_payloads(item))
    elif isinstance(node, dict):
        for key, value in node.items():
            if key in ("on-click-action", "on-select-action") and isinstance(value, dict):
                found.append(value.get("payload") or {})
            else:
                found.extend(_action_payloads(value))
    return found


def test_a_split_field_rides_the_data_exchange_one_plain_reference_per_case():
    # The per-case ``If`` shape stays; the answer never rides one expression over several references.
    # Each case is its own plain ``${form.<case>}`` entry, keyed by the case's component name, for the
    # data endpoint to keep the shown one — so the form is endpoint-driven and has no ``complete``.
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string"},
            "detail": {"type": "string", "title": "Detail", "visibleWhen": {"field": "role", "in": ["a", "b"]}},
        },
    }
    flow_json = build_form_flow(schema)[0]
    children = _screen_children(flow_json)
    ifs = [c for c in children if c.get("type") == "If"]
    assert [c["condition"] for c in ifs] == [
        "${form.role} == ${data.detail__when_0}",
        "${form.role} == ${data.detail__when_1}",
    ]
    assert [c["then"][0]["name"] for c in ifs] == ["detail__0", "detail__1"]
    assert flow_json["data_api_version"] == "3.0"
    action = children[-1]["on-click-action"]
    assert action["name"] == "data_exchange"
    payload = action["payload"]
    assert (payload["role"], payload["detail__0"], payload["detail__1"]) == (
        "${form.role}",
        "${form.detail__0}",
        "${form.detail__1}",
    )
    assert "detail" not in payload
    assert "`" not in json.dumps(flow_json)
    assert '"complete"' not in json.dumps(flow_json)
    _assert_only_identifier_safe_wire_names(flow_json)


def test_a_split_field_makes_the_form_endpoint_driven_and_a_single_value_one_does_not():
    def schema(values: list[str]) -> dict:
        return {
            "type": "object",
            "properties": {
                "role": {"type": "string"},
                "detail": {"type": "string", "visibleWhen": {"field": "role", "in": values}},
            },
        }

    assert form_needs_endpoint(schema(["a", "b"])) is True
    assert form_needs_endpoint(schema(["a"])) is False


def test_a_field_gated_on_a_later_screens_field_is_not_split_and_keeps_the_form_static():
    # A controller drawn after its dependent cannot gate it there: the dependent is one unconditional
    # control, so nothing is drawn per case and the form stays static.
    schema = {
        "type": "object",
        "properties": {
            "detail": {"type": "string", "visibleWhen": {"field": "role", "in": ["a", "b"]}},
            "role": {"type": "string"},
        },
    }
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "detail"}], "kind": "input"},
        {"title": "Second", "elements": [{"kind": "field", "name": "role"}], "kind": "input"},
    ]
    assert form_needs_endpoint(schema, pages) is False
    assert "data_api_version" not in build_form_flow(schema, pages)[0]


def test_a_split_field_on_a_later_screen_makes_the_earlier_step_a_data_exchange():
    # The step that collects the controller fires a data_exchange, so the endpoint builds the next
    # screen's ``__val`` carriers; the later screen draws its cases on the controller's carrier.
    schema = {
        "type": "object",
        "properties": {
            "pick": {"type": "string"},
            "extra": {"type": "string", "visibleWhen": {"field": "pick", "in": ["alpha", "beta"]}},
        },
    }
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "pick"}], "kind": "input"},
        {"title": "Second", "elements": [{"kind": "field", "name": "extra"}], "kind": "input"},
    ]
    flow_json = build_form_flow(schema, pages)[0]
    assert _screen_children(flow_json, 0)[-1]["on-click-action"]["name"] == "data_exchange"
    payload = _screen_children(flow_json, 1)[-1]["on-click-action"]["payload"]
    assert (payload["pick"], payload["extra__0"], payload["extra__1"]) == (
        "${data.pick__val}",
        "${form.extra__0}",
        "${form.extra__1}",
    )
    assert "extra" not in payload


def test_a_reacting_split_field_carries_its_action_on_every_case_with_one_reference_per_case():
    schema = {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["a", "b", "c"]},
            "size": {"type": "string", "enum": ["s", "m"], "visibleWhen": {"field": "kind", "in": ["a", "b"]}},
        },
    }
    reactions = {"field_changed": ["size"], "page_advanced": [], "submitted": False}
    children = _screen_children(build_form_flow(schema, reactions=reactions)[0])
    cases = [node["then"][0] for node in children if node.get("type") == "If"]
    assert [case["name"] for case in cases] == ["size__0", "size__1"]
    for case in cases:
        payload = case["on-select-action"]["payload"]
        assert (payload["tai42_field"], payload["size__0"], payload["size__1"]) == (
            "size",
            "${form.size__0}",
            "${form.size__1}",
        )
        assert "size" not in payload


def test_every_action_payload_of_a_split_form_reads_each_reference_on_its_own():
    # No payload value anywhere combines several references (Meta reads such a value empty).
    schema = {
        "type": "object",
        "properties": {
            "pick": {"type": "string"},
            "extra": {"type": "string", "visibleWhen": {"field": "pick", "in": ["alpha", "beta"]}},
            "extra_note": {"type": "string", "visibleWhen": {"field": "extra", "equals": "other"}},
            "later": {"type": "string", "visibleWhen": {"field": "pick", "in": ["alpha", "beta"]}},
        },
    }
    pages = [
        {
            "title": "First",
            "elements": [
                {"kind": "field", "name": "pick"},
                {"kind": "field", "name": "extra"},
                {"kind": "field", "name": "extra_note"},
            ],
            "kind": "input",
        },
        {"title": "Second", "elements": [{"kind": "field", "name": "later"}], "kind": "input"},
    ]
    payloads = _action_payloads(build_form_flow(schema, pages)[0]["screens"])
    assert len(payloads) == 2
    for payload in payloads:
        for value in payload.values():
            assert not isinstance(value, str) or "${" not in value or re.fullmatch(r"\$\{\w+\.\w+\}", value)


def test_a_per_case_control_named_like_a_property_is_refused():
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string"},
            "detail": {"type": "string", "visibleWhen": {"field": "role", "in": ["a", "b"]}},
            "detail__0": {"type": "string"},
        },
    }
    with pytest.raises(ChannelInputError, match=r"\['detail__0'\] name both a per-case control"):
        build_form_flow(schema)


def test_a_per_case_control_named_like_another_fields_control_is_refused():
    # ``detail-_0`` draws its control as ``detail__0``, the name of ``detail``'s first case.
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string", "enum": ["a", "b", "c"]},
            "detail": {"type": "string", "visibleWhen": {"field": "role", "in": ["a", "b"]}},
            "detail-_0": {"type": "string"},
        },
    }
    with pytest.raises(ChannelInputError, match=r"\['detail__0'\] name both a per-case control"):
        build_form_flow(schema)


def test_a_per_case_control_drawn_by_two_fields_is_refused():
    # ``detail`` inherits ``group``'s cases (``detail__0__0`` …) and ``detail__0`` splits on its own
    # values (``detail__0__0`` …): both fields would draw a ``detail__0__0`` control.
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string", "enum": ["a", "b", "x"]},
            "group": {"type": "string", "enum": ["x", "y"], "visibleWhen": {"field": "role", "in": ["a", "b"]}},
            "detail": {"type": "string", "visibleWhen": {"field": "group", "in": ["x", "y"]}},
            "detail__0": {"type": "string", "visibleWhen": {"field": "role", "in": ["x", "b"]}},
        },
    }
    with pytest.raises(
        ChannelInputError, match=r"\['detail__0__0', 'detail__0__1'\] name more than one per-case control"
    ):
        build_form_flow(schema)


def test_form_ref_refuses_a_field_drawn_per_case():
    with pytest.raises(ValueError, match="drawn per case"):
        form_ref("detail", [("__0", ["${form.role} == 'a'"]), ("__1", ["${form.role} == 'b'"])], {"detail": "detail"})


def test_visible_when_single_value_in_stays_one_plain_if():
    # A single-entry ``in`` is one value: one ``If``, the control keeps its plain name (no suffix) —
    # byte-identical to an ``equals`` predicate, no needless split.
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string"},
            "detail": {"type": "string", "visibleWhen": {"field": "role", "in": ["a"]}},
        },
    }
    ifs = [c for c in _screen_children(build_form_flow(schema)[0]) if c.get("type") == "If"]
    assert len(ifs) == 1
    assert ifs[0]["condition"] == "${form.role} == ${data.detail__when_0}"
    assert ifs[0]["then"][0]["name"] == "detail"


def test_visible_when_chained_dependent_nests_under_its_controllers_case():
    # A field shown on a MULTI-VALUE field renders nested ``If`` per case (no ``||``), both uniquely
    # named; each case rides the data_exchange as its own plain reference.
    schema = {
        "type": "object",
        "properties": {
            "pick": {"type": "string"},
            "extra": {
                "type": "string",
                "title": "Extra",
                "visibleWhen": {"field": "pick", "in": ["alpha", "beta"]},
            },
            "extra_note": {
                "type": "string",
                "title": "Extra note",
                "visibleWhen": {"field": "extra", "equals": "other"},
            },
        },
    }
    flow_json = build_form_flow(schema)[0]
    assert "||" not in json.dumps(flow_json)
    children = _screen_children(flow_json)
    extra_ifs = [c for c in children if c.get("type") == "If" and c["then"][0].get("name", "").startswith("extra__")]
    assert [c["condition"] for c in extra_ifs] == [
        "${form.pick} == ${data.extra__when_0}",
        "${form.pick} == ${data.extra__when_1}",
    ]
    nested = [c for c in children if c.get("type") == "If" and c["then"][0].get("type") == "If"]
    assert len(nested) == 2
    assert nested[0]["condition"] == "${form.pick} == ${data.extra__when_0}"
    inner = nested[0]["then"][0]
    assert inner["condition"] == "${form.extra__0} == ${data.extra_note__when_0}"
    assert inner["then"][0]["name"] == "extra_note__0"
    sent = build_flow_data(schema, {}, None)
    assert (sent["extra__when_0"], sent["extra__when_1"], sent["extra_note__when_0"]) == ("alpha", "beta", "other")
    payload = children[-1]["on-click-action"]["payload"]
    assert {key: payload[key] for key in ("extra__0", "extra__1", "extra_note__0", "extra_note__1")} == {
        "extra__0": "${form.extra__0}",
        "extra__1": "${form.extra__1}",
        "extra_note__0": "${form.extra_note__0}",
        "extra_note__1": "${form.extra_note__1}",
    }
    _assert_only_identifier_safe_wire_names(flow_json)


def test_visible_when_in_over_an_earlier_screen_controller_reads_its_carrier():
    # A multi-value controller on an EARLIER screen is read from its single ``__val`` carrier,
    # so the dependent is one If per value with no controller suffix.
    schema = {
        "type": "object",
        "properties": {
            "pick": {"type": "string"},
            "extra": {"type": "string", "visibleWhen": {"field": "pick", "in": ["alpha", "beta"]}},
        },
    }
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "pick"}], "kind": "input"},
        {"title": "Second", "elements": [{"kind": "field", "name": "extra"}], "kind": "input"},
    ]
    ifs = [c for c in _screen_children(build_form_flow(schema, pages)[0], 1) if c.get("type") == "If"]
    assert [c["condition"] for c in ifs] == [
        "${data.pick__val} == ${data.extra__when_0}",
        "${data.pick__val} == ${data.extra__when_1}",
    ]
    assert [c["then"][0]["name"] for c in ifs] == ["extra__0", "extra__1"]


def test_visible_when_multi_value_on_a_boolean_or_array_field_is_refused():
    # A multi-value ``visibleWhen`` is supported on string-valued fields only: a boolean or array
    # field shown for several values is refused loudly.
    for field_type, extra in (("boolean", {}), ("array", {"items": {"type": "string", "enum": ["x", "y"]}})):
        schema = {
            "type": "object",
            "properties": {
                "pick": {"type": "string"},
                "opt": {"type": field_type, "visibleWhen": {"field": "pick", "in": ["alpha", "beta"]}, **extra},
            },
        }
        with pytest.raises(ChannelInputError, match="only string-valued conditional fields"):
            build_form_flow(schema, option_fields={"opt"})


def test_visible_when_chain_deeper_than_meta_nesting_is_refused():
    # Meta nests at most three ``If``; a dependency chain deeper than that raises, never emits bad JSON.
    props: dict = {"a": {"type": "string"}}
    prev = "a"
    for i in range(1, 5):  # a<-b<-c<-d<-e : e's chain is four deep
        key = chr(ord("a") + i)
        props[key] = {"type": "string", "visibleWhen": {"field": prev, "in": ["x", "y"]}}
        prev = key
    with pytest.raises(ChannelInputError, match="nests at most"):
        build_form_flow({"type": "object", "properties": props})


@pytest.mark.parametrize(
    "values",
    [["כן", "לא"], ["نعم", "لا"], ["да", "нет"], ["a!", "a?"], ["ok", "!!!"], ["init", "b"]],
)
def test_a_case_is_named_by_its_values_place_whatever_its_characters(values: list[str]):
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string", "enum": [*values, "other"]},
            "detail": {"type": "string", "visibleWhen": {"field": "role", "in": values}},
        },
    }
    flow_json = build_form_flow(schema)[0]
    cases = [node for node in _screen_children(flow_json) if node["type"] == "If"]
    assert [(case["condition"], case["then"][0]["name"]) for case in cases] == [
        ("${form.role} == ${data.detail__when_0}", "detail__0"),
        ("${form.role} == ${data.detail__when_1}", "detail__1"),
    ]
    sent = build_flow_data(schema, {}, None)
    assert [sent["detail__when_0"], sent["detail__when_1"]] == values
    _assert_only_identifier_safe_wire_names(flow_json)


_LISTED = {"type": "string", "enum": ["a", "b", "c"]}


@pytest.mark.parametrize(
    "controller",
    [
        {**_LISTED, "control": "chips"},
        {"type": "array", "items": _LISTED},
        {"type": "array", "items": _LISTED, "control": "chips"},
    ],
)
@pytest.mark.parametrize("test", [{"equals": "a"}, {"in": ["a", "b"]}, {"notEmpty": True}])
@pytest.mark.parametrize("groups", [(("picks", "why"),), (("picks",), ("why",)), (("why",), ("picks",))])
def test_a_condition_on_a_field_whose_value_is_a_list_is_refused(controller: dict, test: dict, groups):
    shown = {"type": "string", "visibleWhen": {"field": "picks", **test}}
    schema = {"type": "object", "properties": {"picks": controller, "why": shown}}
    refusal = (
        "form property 'why': visibleWhen names 'picks', whose value is a list; WhatsApp compares a text, "
        "a number or a yes/no alone"
    )
    with pytest.raises(ChannelInputError) as raised:
        build_form_flow(schema, _keypad_pages(*groups))
    assert str(raised.value) == refusal


_ADVANCING = {"field_changed": [], "page_advanced": ["0"], "submitted": False, "choices": []}


def _conditions_of(screen: dict, name: str) -> list[str]:
    # The conditions of the ``If`` nodes around the control ``name``, outermost first.
    def walk(nodes: list[dict], above: list[str]) -> list[str] | None:
        for node in nodes:
            if node.get("name") == name:
                return above
            if node["type"] == "If" and (found := walk(node["then"], [*above, node["condition"]])) is not None:
                return found
        return None

    found = walk(screen["layout"]["children"], [])
    assert found is not None
    return found


@pytest.mark.parametrize(
    ("controller", "value", "held", "carried"),
    [
        ({"type": "boolean"}, True, True, True),
        ({"type": "boolean", "control": "radio"}, True, "true", "true"),
        ({"type": "integer"}, 3, 3, "3"),
        ({"type": "string", "inputMode": "numeric"}, "007", 7, "007"),
        ({"type": "string"}, "Ana", "Ana", "Ana"),
    ],
)
@pytest.mark.parametrize("reactions", [None, _ADVANCING])
def test_a_condition_compares_its_controller_in_the_kind_its_page_reads_it_in(
    controller: dict, value: object, held: object, carried: object, reactions: dict | None
):
    # ``near`` stands beside its controller, ``late`` on the page after it.
    shown = {"type": "string", "visibleWhen": {"field": "c", "equals": value}}
    schema = {"type": "object", "properties": {"c": controller, "near": shown, "late": shown}}
    pages = _keypad_pages(("c", "near"), ("late",))
    first, second = build_form_flow(schema, pages, reactions=reactions)[0]["screens"]
    in_place = reactions is None and isinstance(held, int) and not isinstance(held, bool)
    later = "${screen.SCREEN_A.form.c}" if in_place else "${data.c__val}"
    assert _conditions_of(first, "near") == ["${form.c} == ${data.near__when_0}"]
    assert _conditions_of(second, "late") == [f"{later} == ${{data.late__when_0}}"]
    kinds = {bool: "boolean", int: "number", str: "string"}
    assert first["data"]["near__when_0"]["type"] == kinds[type(held)]
    assert first["data"]["late__when_0"]["type"] == kinds[type(held)]
    read_later = held if reactions is None else carried
    assert second["data"]["late__when_0"]["type"] == kinds[type(read_later)]
    sent = build_flow_data(schema, {}, None, pages, reactions=reactions)
    assert [(sent[key], type(sent[key])) for key in ("near__when_0", "late__when_0")] == [(held, type(held))] * 2


@pytest.mark.parametrize("groups", [(("agree", "why"),), (("agree",), ("why",))])
def test_a_field_shown_by_a_filled_tick_box_has_no_condition_of_its_own(groups):
    # A tick box always holds an answer, ticked or not.
    shown = {"type": "string", "visibleWhen": {"field": "agree", "notEmpty": True}}
    schema = {"type": "object", "properties": {"agree": {"type": "boolean"}, "why": shown}}
    assert _conditions_of(build_form_flow(schema, _keypad_pages(*groups))[0]["screens"][-1], "why") == []


def test_a_field_shown_by_a_filled_tick_box_hides_with_the_tick_box():
    properties = {
        "owner": {"type": "string"},
        "agree": {"type": "boolean", "visibleWhen": {"field": "owner", "equals": "Ana"}},
        "why": {"type": "string", "visibleWhen": {"field": "agree", "notEmpty": True}},
    }
    [screen] = build_form_flow({"type": "object", "properties": properties})[0]["screens"]
    assert _conditions_of(screen, "why") == ["${form.owner} == ${data.agree__when_0}"]


_CHAIN_OVER_PAGES = {
    "type": "object",
    "properties": {
        "n": {"type": "integer"},
        "team": {"type": "string", "visibleWhen": {"field": "n", "equals": 3}},
        "between": {"type": "string"},
        "why": {"type": "string", "visibleWhen": {"field": "team", "equals": "Red"}},
    },
}
_CHAIN_GROUPS = (("n", "team"), ("between",), ("why",))


@pytest.mark.parametrize(
    ("reactions", "number", "kind"),
    [(None, "${screen.SCREEN_A.form.n}", "number"), (_ADVANCING, "${data.n__val}", "string")],
)
def test_a_field_hides_with_its_controller_on_an_earlier_page(reactions: dict | None, number: str, kind: str):
    pages = [*_keypad_pages(*_CHAIN_GROUPS), {"title": "Review", "elements": [], "kind": "review"}]
    screens = build_form_flow(_CHAIN_OVER_PAGES, pages, reactions=reactions)[0]["screens"]
    conditions = [f"{number} == ${{data.team__when_0}}", "${data.team__val} == ${data.why__when_0}"]
    assert _conditions_of(screens[2], "why") == conditions
    # The values both conditions compare with ride every page up to it.
    declared = [{key: screen["data"].get(key, {}).get("type") for key in ("team__when_0",)} for screen in screens]
    assert declared == [{"team__when_0": each} for each in ("number", kind, kind, None)]
    assert all("why__when_0" in screen["data"] for screen in screens[:3])
    if reactions is None:
        footers = [screen["layout"]["children"][-1]["on-click-action"]["payload"] for screen in screens]
        assert [footer.get("team__when_0") for footer in footers] == ["${data.team__when_0}"] * 2 + [None] * 2
    line = screens[3]["layout"]["children"][-2]
    asked = [each.replace("${data.", "${screen.SCREEN_C.data.") for each in conditions]
    assert [line["condition"], line["then"][0]["condition"]] == asked


def test_a_field_whose_controller_was_drawn_per_case_is_drawn_per_case_on_a_later_page():
    properties = {
        "kind": {"type": "string"},
        "team": {"type": "string", "visibleWhen": {"field": "kind", "in": ["a", "b"]}},
        "why": {"type": "string", "visibleWhen": {"field": "team", "equals": "Red"}},
    }
    pages = _keypad_pages(("kind", "team"), ("why",))
    later = build_form_flow({"type": "object", "properties": properties}, pages)[0]["screens"][1]
    for index in range(2):
        assert _conditions_of(later, f"why__{index}") == [
            f"${{data.kind__val}} == ${{data.team__when_{index}}}",
            "${data.team__val} == ${data.why__when_0}",
        ]


def test_a_chain_of_conditions_over_pages_is_held_to_metas_nesting():
    names = ["a", "b", "c", "d", "e"]
    shown = {
        name: {"type": "string", "visibleWhen": {"field": above, "equals": "x"}}
        for above, name in itertools.pairwise(names)
    }
    schema = {"type": "object", "properties": {"a": {"type": "string"}, **shown}}
    with pytest.raises(ChannelInputError, match="'e': visibleWhen dependency chain is 4 deep"):
        build_form_flow(schema, _keypad_pages(*((name,) for name in names)))


@pytest.mark.parametrize("groups", [(("a", "b"),), (("a",), ("b",))])
def test_two_fields_each_shown_by_the_other_are_drawn_under_both_conditions(groups):
    properties = {
        "a": {"type": "string", "visibleWhen": {"field": "b", "equals": "y"}},
        "b": {"type": "string", "visibleWhen": {"field": "a", "equals": "x"}},
    }
    last = build_form_flow({"type": "object", "properties": properties}, _keypad_pages(*groups))[0]["screens"][-1]
    a = "${form.a}" if len(groups) == 1 else "${data.a__val}"
    assert _conditions_of(last, "b") == ["${form.b} == ${data.a__when_0}", f"{a} == ${{data.b__when_0}}"]


def test_visible_when_empty_in_is_refused():
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string"},
            "detail": {"type": "string", "visibleWhen": {"field": "role", "in": []}},
        },
    }
    with pytest.raises(ChannelInputError, match="names no value"):
        build_form_flow(schema)


def test_visible_when_not_empty_condition():
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string"},
            "detail": {"type": "string", "visibleWhen": {"field": "role", "notEmpty": True}},
        },
    }
    children = _screen_children(build_form_flow(schema)[0])
    conditional = next(child for child in children if child.get("type") == "If")
    assert conditional["condition"] == "${form.role} != ''"


# -- A: reacting (endpoint-driven) flow -------------------------------------------


def test_reacting_field_change_publishes_endpoint_driven_with_a_data_exchange_action():
    schema = {"type": "object", "properties": {"pick": {"type": "string", "enum": ["a", "b"]}}, "required": ["pick"]}
    reactions = {"field_changed": ["pick"], "page_advanced": [], "submitted": False, "choices": []}
    flow_json, _ = build_form_flow(schema, reactions=reactions)
    assert flow_json["data_api_version"] == "3.0"
    assert flow_json["routing_model"] == {"SCREEN_A": []}
    field = _controls(flow_json)[0]
    action = field["on-select-action"]
    assert action["name"] == "data_exchange"
    assert action["payload"]["tai42_event"] == "field_changed"
    assert action["payload"]["tai42_field"] == "pick"
    assert action["payload"]["pick"] == "${form.pick}"


def test_reacting_field_change_on_a_chips_control_attaches_an_on_select_action():
    # A ChipsSelector is a selectable control, so a field_changed reaction attaches to it.
    schema = {
        "type": "object",
        "properties": {"pick": {"type": "string", "enum": ["a", "b", "c"], "control": "chips"}},
        "required": ["pick"],
    }
    reactions = {"field_changed": ["pick"], "page_advanced": [], "submitted": False, "choices": []}
    field = _controls(build_form_flow(schema, reactions=reactions)[0])[0]
    assert field["type"] == "ChipsSelector"
    assert field["on-select-action"]["payload"]["tai42_event"] == "field_changed"


def test_reacting_submit_turns_the_terminal_footer_into_a_data_exchange():
    schema = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}
    reactions = {"field_changed": [], "page_advanced": [], "submitted": True, "choices": []}
    flow_json, _ = build_form_flow(schema, reactions=reactions)
    footer = _screen_children(flow_json)[-1]
    assert footer["on-click-action"]["name"] == "data_exchange"
    assert footer["on-click-action"]["payload"]["tai42_event"] == "submitted"
    assert footer["on-click-action"]["payload"]["note"] == "${form.note}"


def test_reacting_page_advance_turns_the_step_footer_into_a_data_exchange():
    schema = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}}
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "a"}], "kind": "input"},
        {"title": "Second", "elements": [{"kind": "field", "name": "b"}], "kind": "input"},
    ]
    reactions = {"field_changed": [], "page_advanced": ["First"], "submitted": False, "choices": []}
    flow_json, _ = build_form_flow(schema, pages, reactions=reactions)
    step_footer = _screen_children(flow_json, 0)[-1]
    assert step_footer["on-click-action"]["name"] == "data_exchange"
    assert step_footer["on-click-action"]["payload"]["tai42_event"] == "page_advanced"
    assert step_footer["on-click-action"]["payload"]["tai42_page"] == "First"


def test_field_changed_on_a_text_field_is_refused():
    schema = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}
    reactions = {"field_changed": ["note"], "page_advanced": [], "submitted": False, "choices": []}
    with pytest.raises(ChannelInputError, match="selectable control"):
        build_form_flow(schema, reactions=reactions)


def test_reacting_form_property_colliding_with_a_reserved_marker_is_refused():
    schema = {"type": "object", "properties": {"tai42_event": {"type": "string"}}, "required": ["tai42_event"]}
    reactions = {"field_changed": [], "page_advanced": [], "submitted": True, "choices": []}
    with pytest.raises(ChannelInputError, match="reserved data-endpoint markers"):
        build_form_flow(schema, reactions=reactions)


def test_empty_reactions_block_stays_a_static_flow():
    schema = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}
    reactions = {"field_changed": [], "page_advanced": [], "submitted": False, "choices": []}
    flow_json, _ = build_form_flow(schema, reactions=reactions)
    assert "data_api_version" not in flow_json
    assert _screen_children(flow_json)[-1]["on-click-action"]["name"] == "complete"


def test_options_on_a_non_choice_property_are_refused_in_flow_data():
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    with pytest.raises(ChannelInputError, match="choice control"):
        build_flow_data(schema, {}, {"n": [{"value": "x"}]})


# -- branch coverage: choice-type, slots, conditions, reaction payloads -----------

from tai42_channel_whatsapp.flows_choices import choice_component_type  # noqa: E402
from tai42_channel_whatsapp.flows_resolve import slot_datanames  # noqa: E402


def test_choice_component_type_classifies_an_array_as_checkbox():
    assert choice_component_type({"type": "array", "items": {"type": "string"}}) == "CheckboxGroup"


def test_slot_datanames_disambiguate_a_sanitisation_collision():
    pages = [{"title": "T", "elements": [{"kind": "body", "slot": "a!"}, {"kind": "body", "slot": "a?"}]}]
    mapping = slot_datanames(pages)
    assert len(set(mapping.values())) == 2


def test_visible_when_compares_a_boolean_and_a_number_as_their_controls_hold_them():
    # An opt-in holds a boolean, a number field a number.
    schema = {
        "type": "object",
        "properties": {
            "agree": {"type": "boolean"},
            "n": {"type": "integer"},
            "x": {"type": "string", "visibleWhen": {"field": "agree", "equals": True}},
            "y": {"type": "string", "visibleWhen": {"field": "n", "equals": 3}},
        },
    }
    screen = build_form_flow(schema)[0]["screens"][0]
    conditions = [child["condition"] for child in screen["layout"]["children"] if child.get("type") == "If"]
    assert conditions == [
        "${form.agree} == ${data.x__when_0}",
        "${form.n} == ${data.y__when_0}",
    ]
    types = {key: screen["data"][key]["type"] for key in ("x__when_0", "y__when_0")}
    assert types == {"x__when_0": "boolean", "y__when_0": "number"}
    sent = build_flow_data(schema, {}, None)
    assert {key: sent[key] for key in types} == {"x__when_0": True, "y__when_0": 3}


@pytest.mark.parametrize("mode", ["numeric", "decimal"])
def test_a_text_field_with_the_number_keypad_is_compared_as_a_number(mode: str):
    keypad = {"type": "string", "inputMode": mode}
    shown = {"type": "string", "visibleWhen": {"field": "n", "equals": "3"}}
    schema = {"type": "object", "properties": {"n": keypad, "note": shown}}
    [screen] = build_form_flow(schema)[0]["screens"]
    assert screen["data"]["note__when_0"]["type"] == "number"
    assert build_flow_data(schema, {}, {})["note__when_0"] == 3


@pytest.mark.parametrize(
    ("controller", "value", "kind"),
    [
        ({"type": "boolean"}, "false", "string"),
        ({"type": "boolean"}, False, "boolean"),
        ({"type": "integer"}, "3", "string"),
        ({"type": "integer"}, 3, "number"),
        ({"type": "string"}, 3, "number"),
        ({"type": "string", "inputMode": "numeric"}, "three", "string"),
    ],
)
def test_a_compared_value_goes_out_as_it_is_written(controller: dict, value: object, kind: str):
    # Meta refuses a value of another kind than the control's; turned into it, the condition would say something else.
    shown = {"type": "string", "visibleWhen": {"field": "n", "equals": value}}
    schema = {"type": "object", "properties": {"n": controller, "why": shown}}
    [screen] = build_form_flow(schema)[0]["screens"]
    sent = build_flow_data(schema, {}, {})["why__when_0"]
    assert (sent, type(sent)) == (value, type(value))
    assert screen["data"]["why__when_0"]["type"] == kind


def _keypad_pages(*groups: tuple[str, ...]) -> list[dict]:
    fields = [[{"kind": "field", "name": name} for name in names] for names in groups]
    return [{"title": str(n), "elements": elements, "kind": "input"} for n, elements in enumerate(fields)]


@pytest.mark.parametrize(
    "keypad",
    [
        {"type": "integer"},
        {"type": "number"},
        {"type": "string", "inputMode": "numeric"},
        {"type": "string", "inputMode": "decimal"},
    ],
)
def test_a_number_keypads_value_is_read_in_place_on_the_pages_after_its_own(keypad: dict):
    # Meta refuses it in a text carrier when the Flow is published, and in a number carrier when it runs.
    shown = {"type": "string", "visibleWhen": {"field": "n", "equals": 3}}
    schema = {
        "type": "object",
        "properties": {"n": {**keypad, "title": "N"}, "why": {**shown, "title": "Why"}, "note": {"type": "string"}},
    }
    pages = [*_keypad_pages(("n",), ("why",), ("note",)), {"title": "Check", "elements": [], "kind": "review"}]
    screens = build_form_flow(schema, pages)[0]["screens"]
    read = "${screen.SCREEN_A.form.n}"
    assert not [s["id"] for s in screens if "n__val" in s["data"]]
    footers = [screen["layout"]["children"][-1]["on-click-action"] for screen in screens]
    assert not [f for f in footers if "n__val" in f["payload"]]
    assert screens[1]["layout"]["children"][0]["condition"] == f"{read} == ${{data.why__when_0}}"
    assert screens[1]["data"]["why__when_0"]["type"] == "number"
    assert build_flow_data(schema, {}, {}, pages)["why__when_0"] == 3
    assert screens[3]["layout"]["children"][0] == {"type": "TextBody", "text": f"`'N: ' {read}`"}
    assert footers[3]["payload"]["N"] == read
    assert footers[3]["payload"]["Why"] == "${data.why__val}"


def test_an_endpoint_driven_form_carries_a_number_keypads_value_and_compares_it_as_text():
    shown = {"type": "string", "visibleWhen": {"field": "n", "equals": 3}}
    schema = {"type": "object", "properties": {"n": {"type": "integer"}, "why": shown}}
    pages = _keypad_pages(("n",), ("why",))
    reactions = {"field_changed": [], "page_advanced": ["0"], "submitted": False, "choices": []}
    first, second = build_form_flow(schema, pages, reactions=reactions)[0]["screens"]
    assert first["layout"]["children"][-1]["on-click-action"]["name"] == "data_exchange"
    assert second["layout"]["children"][0]["condition"] == "${data.n__val} == ${data.why__when_0}"
    assert second["data"]["why__when_0"]["type"] == second["data"]["n__val"]["type"] == "string"
    # The keypad's own page reads a number; the data endpoint hands the next page the text.
    assert first["data"]["why__when_0"]["type"] == "number"
    assert build_flow_data(schema, {}, {}, pages, reactions=reactions)["why__when_0"] == 3


@pytest.mark.parametrize(
    ("groups", "read"), [((("n", "why"),), "${form.n}"), ((("n",), ("why",)), "${screen.SCREEN_A.form.n}")]
)
def test_a_field_shown_by_a_filled_number_asks_for_any_number_at_all(groups, read: str):
    shown = {"type": "string", "visibleWhen": {"field": "n", "notEmpty": True}}
    schema = {"type": "object", "properties": {"n": {"type": "integer"}, "why": shown}}
    screens = build_form_flow(schema, _keypad_pages(*groups))[0]["screens"]
    [condition] = [c["condition"] for c in screens[-1]["layout"]["children"] if c["type"] == "If"]
    assert condition == f"({read} >= 0) || ({read} < 0)"


def test_a_text_field_with_the_number_keypad_and_choices_is_compared_as_its_list_holds_it():
    listed = {"type": "string", "inputMode": "numeric"}
    shown = {"type": "string", "visibleWhen": {"field": "n", "equals": "3"}}
    schema = {"type": "object", "properties": {"n": listed, "note": shown}}
    [screen] = build_form_flow(schema, option_fields={"n"})[0]["screens"]
    assert screen["data"]["note__when_0"]["type"] == "string"
    assert build_flow_data(schema, {}, {"n": [{"value": "3"}]})["note__when_0"] == "3"


def test_an_endpoint_form_property_named_like_a_compared_value_is_refused():
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string"},
            "detail": {"type": "string", "visibleWhen": {"field": "role", "in": ["a", "b"]}},
            "detail__when_1": {"type": "string"},
        },
    }
    with pytest.raises(ChannelInputError, match=r"\['detail__when_1'\] collide"):
        build_form_flow(schema)


def test_visible_when_on_earlier_screen_uses_the_val_carrier():
    schema = {
        "type": "object",
        "properties": {
            "role": {"type": "string"},
            "detail": {"type": "string", "visibleWhen": {"field": "role", "equals": "admin"}},
        },
    }
    pages = [
        {"title": "One", "elements": [{"kind": "field", "name": "role"}], "kind": "input"},
        {"title": "Two", "elements": [{"kind": "field", "name": "detail"}], "kind": "input"},
    ]
    conditional = next(c for c in _screen_children(build_form_flow(schema, pages)[0], 1) if c.get("type") == "If")
    assert conditional["condition"] == "${data.role__val} == ${data.detail__when_0}"


def test_visible_when_referencing_a_later_field_is_left_unwrapped():
    # The controlling field is on a LATER screen, unreadable here, so no client-side If is
    # emitted (the answer facet still enforces visibility).
    schema = {
        "type": "object",
        "properties": {
            "detail": {"type": "string", "visibleWhen": {"field": "role", "equals": "admin"}},
            "role": {"type": "string"},
        },
    }
    pages = [
        {"title": "One", "elements": [{"kind": "field", "name": "detail"}], "kind": "input"},
        {"title": "Two", "elements": [{"kind": "field", "name": "role"}], "kind": "input"},
    ]
    children = _screen_children(build_form_flow(schema, pages)[0], 0)
    assert all(child.get("type") != "If" for child in children)
    assert any(child.get("name") == "detail" for child in children)


def test_reacting_optin_field_change_uses_on_click_action():
    schema = {"type": "object", "properties": {"agree": {"type": "boolean"}}, "required": ["agree"]}
    reactions = {"field_changed": ["agree"], "page_advanced": [], "submitted": False, "choices": []}
    field = _controls(build_form_flow(schema, reactions=reactions)[0])[0]
    assert field["on-click-action"]["name"] == "data_exchange"


def test_reacting_submit_on_multipage_includes_earlier_values_via_val_carrier():
    schema = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}}
    pages = [
        {"title": "One", "elements": [{"kind": "field", "name": "a"}], "kind": "input"},
        {"title": "Two", "elements": [{"kind": "field", "name": "b"}], "kind": "input"},
    ]
    reactions = {"field_changed": [], "page_advanced": [], "submitted": True, "choices": []}
    footer = _screen_children(build_form_flow(schema, pages, reactions=reactions)[0], 1)[-1]
    payload = footer["on-click-action"]["payload"]
    assert payload["a"] == "${data.a__val}"
    assert payload["b"] == "${form.b}"


def test_reacting_field_changed_naming_unknown_field_is_refused():
    schema = {"type": "object", "properties": {"a": {"type": "string", "enum": ["x"]}}}
    reactions = {"field_changed": ["missing"], "page_advanced": [], "submitted": False, "choices": []}
    with pytest.raises(ChannelInputError, match="unknown property"):
        build_form_flow(schema, reactions=reactions)


def test_build_flow_data_requires_a_properties_object():
    with pytest.raises(ChannelInputError, match="non-empty 'properties'"):
        build_flow_data({"type": "object"}, {}, {})


def test_build_flow_data_array_without_options_or_enum_is_refused():
    schema = {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}}}}
    with pytest.raises(ChannelInputError, match=r"property 'tags': a multiple-choice .* needs an 'items' enum"):
        build_flow_data(schema, {}, {})


# -- branch coverage: choice-control refusal, button-label cap, merged-range edges ---------

from tai42_channel_whatsapp.flows_components import range_pairs  # noqa: E402
from tai42_channel_whatsapp.flows_endpoint import attach_field_reaction  # noqa: E402


@pytest.mark.parametrize("control", ["chips", "dropdown", "radio"])
def test_a_choice_control_with_no_list_at_the_send_is_refused(control: str):
    schema = {"type": "object", "properties": {"pick": {"type": "string", "control": control}}}
    with pytest.raises(ChannelInputError, match=f"property 'pick' has control '{control}' and no choice list"):
        build_flow_data(schema, {}, {})


def test_page_button_label_that_is_not_a_string_is_refused():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    pages = [{"title": "P", "elements": [{"kind": "field", "name": "a"}], "button_label": 123}]
    with pytest.raises(ChannelInputError, match="button_label must be a string"):
        build_form_flow(schema, pages)


def test_range_start_pair_on_non_date_fields_draws_two_plain_controls():
    # ``rangeStart`` merges only a pair of date fields; on plain strings the pair never merges and both
    # ends draw as their own TextInput.
    schema = {
        "type": "object",
        "properties": {"start": {"type": "string"}, "end": {"type": "string", "rangeStart": "start"}},
    }
    controls = _controls(build_form_flow(schema)[0])
    assert {c["name"] for c in controls} == {"start", "end"}
    assert all(c["type"] == "TextInput" for c in controls)


def test_range_pairs_skips_a_non_dict_property():
    # A property whose schema is not an object contributes no merge (guarded before any date check).
    assert range_pairs(["start", "end"], {"start": {"type": "string", "format": "date"}, "end": "oops"}, set()) == {}


def test_merged_range_union_skips_a_non_string_unavailable_entry():
    # A non-string entry in an end's ``unavailableDates`` is ignored when the merged control's exclusions
    # are unioned; only the real date string survives.
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date", "unavailableDates": ["2026-01-01", 5]},
            "end": {"type": "string", "format": "date", "rangeStart": "start"},
        },
        "required": ["start", "end"],
    }
    picker = _controls(build_form_flow(schema)[0])[0]
    assert picker["type"] == "CalendarPicker"
    assert picker["unavailable-dates"] == "${data.start__unavailable}"
    assert build_flow_data(schema, {}, {})["start__unavailable"] == ["2026-01-01"]


def test_merged_range_prefill_that_is_not_an_iso_date_is_refused():
    schema = _range_schema()
    with pytest.raises(ChannelInputError, match="YYYY-MM-DD"):
        build_flow_data(schema, {"start": "not-a-date"}, {})


def test_attach_field_reaction_on_a_non_selectable_control_is_refused():
    # A plain text control has no on-change event on WhatsApp; attaching a field_changed reaction to one
    # is refused loudly.
    component = {"type": "TextInput", "name": "note", "label": "note"}
    with pytest.raises(ChannelInputError, match="selectable control"):
        attach_field_reaction(component, "note", ["note"], [], {"note": "note"}, {"note": [("", [])]}, {}, {})


def test_merged_range_data_model_on_a_later_screen_omits_the_end_init():
    # The merged pair sits on the SECOND screen; its ``data`` declares the START's range ``init`` and no
    # ``init`` for the merged-away END.
    schema = {
        "type": "object",
        "properties": {
            "note": {"type": "string"},
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start"},
        },
    }
    pages = [
        {"title": "Note", "elements": [{"kind": "field", "name": "note"}], "kind": "input"},
        {
            "title": "Dates",
            "elements": [{"kind": "field", "name": "start"}, {"kind": "field", "name": "end"}],
            "kind": "input",
        },
    ]
    data = build_form_flow(schema, pages)[0]["screens"][1]["data"]
    assert "start__init" in data
    assert "end__init" not in data


def test_merged_range_val_carrier_on_a_later_screen_omits_the_end_val():
    # The merged pair sits on the FIRST screen; a later screen declares the START's range ``__val`` and
    # no ``__val`` for the merged-away END.
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start"},
            "note": {"type": "string"},
        },
    }
    pages = [
        {
            "title": "Dates",
            "elements": [{"kind": "field", "name": "start"}, {"kind": "field", "name": "end"}],
            "kind": "input",
        },
        {"title": "Note", "elements": [{"kind": "field", "name": "note"}], "kind": "input"},
    ]
    data = build_form_flow(schema, pages)[0]["screens"][1]["data"]
    assert "start__val" in data
    assert "end__val" not in data


def test_merged_range_step_footer_forwards_only_the_start_carrier():
    # A 3-screen form with the merged pair on the FIRST screen: the navigate payloads carry the START's
    # range ``__val`` and nothing for the merged END, both from the this-screen and the earlier-screen
    # forward loops.
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start"},
            "mid": {"type": "string"},
            "note": {"type": "string"},
        },
    }
    pages = [
        {
            "title": "Dates",
            "elements": [{"kind": "field", "name": "start"}, {"kind": "field", "name": "end"}],
            "kind": "input",
        },
        {"title": "Mid", "elements": [{"kind": "field", "name": "mid"}], "kind": "input"},
        {"title": "Note", "elements": [{"kind": "field", "name": "note"}], "kind": "input"},
    ]
    flow_json = build_form_flow(schema, pages)[0]
    first = _screen_children(flow_json, 0)[-1]["on-click-action"]["payload"]
    assert "start__val" in first
    assert "end__val" not in first
    second = _screen_children(flow_json, 1)[-1]["on-click-action"]["payload"]
    assert "start__val" in second
    assert "end__val" not in second


def test_merged_range_step_footer_forwards_only_the_start_init_to_a_later_pair():
    # A 3-screen form with the merged pair on the SECOND screen: the first screen's navigate forwards the
    # START's range ``init`` downstream and nothing for the merged END (the later-screen forward loop).
    schema = {
        "type": "object",
        "properties": {
            "mid": {"type": "string"},
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start"},
            "note": {"type": "string"},
        },
    }
    pages = [
        {"title": "Mid", "elements": [{"kind": "field", "name": "mid"}], "kind": "input"},
        {
            "title": "Dates",
            "elements": [{"kind": "field", "name": "start"}, {"kind": "field", "name": "end"}],
            "kind": "input",
        },
        {"title": "Note", "elements": [{"kind": "field", "name": "note"}], "kind": "input"},
    ]
    first = _screen_children(build_form_flow(schema, pages)[0], 0)[-1]["on-click-action"]["payload"]
    assert "start__init" in first
    assert "end__init" not in first


def test_submitted_reaction_payload_omits_the_merged_range_end_same_screen():
    # A reacting ``submitted`` single-screen form: the terminal data_exchange payload carries the START's
    # range reference and no entry for the merged-away END (the this-screen payload loop).
    schema = _range_schema()
    reactions = {"field_changed": [], "page_advanced": [], "submitted": True, "choices": []}
    payload = _screen_children(build_form_flow(schema, reactions=reactions)[0])[-1]["on-click-action"]["payload"]
    assert payload["start"] == "${form.start}"
    assert "end" not in payload


def test_submitted_reaction_payload_omits_the_merged_range_end_earlier_screen():
    # A reacting ``submitted`` 2-screen form with the merged pair on the FIRST screen: the terminal
    # payload carries the START's ``__val`` carrier and no entry for the merged-away END.
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start"},
            "note": {"type": "string"},
        },
    }
    pages = [
        {
            "title": "Dates",
            "elements": [{"kind": "field", "name": "start"}, {"kind": "field", "name": "end"}],
            "kind": "input",
        },
        {"title": "Note", "elements": [{"kind": "field", "name": "note"}], "kind": "input"},
    ]
    reactions = {"field_changed": [], "page_advanced": [], "submitted": True, "choices": []}
    footer = _screen_children(build_form_flow(schema, pages, reactions=reactions)[0], 1)[-1]
    payload = footer["on-click-action"]["payload"]
    assert payload["start"] == "${data.start__val}"
    assert "end" not in payload


def test_field_changed_on_a_merged_range_end_attaches_the_reaction_to_the_range_control():
    # A ``field_changed`` naming either end of a merged pair attaches the one on-select-action to the
    # single range control, named by the end that declared the trigger.
    schema = _range_schema()
    reactions = {"field_changed": ["end"], "page_advanced": [], "submitted": False, "choices": []}
    picker = _controls(build_form_flow(schema, reactions=reactions)[0])[0]
    assert picker["type"] == "CalendarPicker"
    assert picker["mode"] == "range"
    assert picker["on-select-action"]["name"] == "data_exchange"
    assert picker["on-select-action"]["payload"]["tai42_field"] == "end"


# --- the boolean review readback and the ask-less form-line carriers ---------------------------

_READBACK_SCHEMA = {
    "type": "object",
    "properties": {"agree": {"type": "boolean", "title": "Agree"}, "note": {"type": "string", "title": "Note"}},
}
_READBACK_PAGES = [
    {
        "title": "Ask",
        "elements": [{"kind": "field", "name": "agree"}, {"kind": "field", "name": "note"}],
        "kind": "input",
    },
    {"title": "Review", "elements": [], "kind": "review"},
]


def _readback(flow_json: dict) -> list[dict]:
    return [
        child for child in _screen_children(flow_json, 1) if child["type"] == "If" or "__val}" in child.get("text", "")
    ]


def test_a_review_page_reads_a_boolean_back_through_an_if_with_the_default_words():
    flow_json, _ = build_form_flow(_READBACK_SCHEMA, _READBACK_PAGES)
    assert _readback(flow_json) == [
        {
            "type": "If",
            "condition": "${data.agree__val}",
            "then": [{"type": "TextBody", "text": "Agree: Yes"}],
            "else": [{"type": "TextBody", "text": "Agree: No"}],
        },
        {"type": "TextBody", "text": "`'Note: ' ${data.note__val}`"},
    ]


def test_the_callers_boolean_words_fill_the_readback_and_leave_every_other_line():
    flow_json, _ = build_form_flow(_READBACK_SCHEMA, _READBACK_PAGES, boolean_words={"agree": ("Si", "No grazie")})
    boolean, other = _readback(flow_json)
    assert boolean["then"] == [{"type": "TextBody", "text": "Agree: Si"}]
    assert boolean["else"] == [{"type": "TextBody", "text": "Agree: No grazie"}]
    assert other == {"type": "TextBody", "text": "`'Note: ' ${data.note__val}`"}


def test_the_boolean_words_fold_into_the_flow_key():
    _, default_key = build_form_flow(_READBACK_SCHEMA, _READBACK_PAGES)
    _, worded_key = build_form_flow(_READBACK_SCHEMA, _READBACK_PAGES, boolean_words={"agree": ("Si", "No")})
    _, same_key = build_form_flow(_READBACK_SCHEMA, _READBACK_PAGES, boolean_words={"agree": ("Si", "No")})
    assert default_key != worded_key
    assert worded_key == same_key


def test_a_readback_line_over_the_text_body_cap_is_refused_at_build():
    with pytest.raises(ChannelInputError, match=r"form property 'agree': review readback line is 4097 characters"):
        build_form_flow(_READBACK_SCHEMA, _READBACK_PAGES, boolean_words={"agree": ("x" * 4090, "No")})
    # At the cap it builds: "Agree: " is 7 characters.
    build_form_flow(_READBACK_SCHEMA, _READBACK_PAGES, boolean_words={"agree": ("x" * 4089, "No")})


def _review_of_conditional(
    agree: dict, *groups: tuple[str, ...], reactions: dict | None = None, **fields: dict
) -> dict:
    schema = {"type": "object", "properties": {**fields, "agree": {"type": "boolean", "title": "Agree", **agree}}}
    pages = [*_keypad_pages(*groups), {"title": "Review", "elements": [], "kind": "review"}]
    return build_form_flow(schema, pages, reactions=reactions)[0]["screens"][-1]


_AGREE_LINES = [
    {"type": "TextBody", "text": "Agree: Yes", "visible": "${data.agree__val}"},
    {"type": "TextBody", "text": "Agree: No", "visible": "`${data.agree__val} == false`"},
]
_SHOWN_FOR_ANA = {"visibleWhen": {"field": "owner", "equals": "Ana"}}


@pytest.mark.parametrize(
    ("groups", "condition"),
    [
        ((("owner", "agree"),), "${screen.SCREEN_A.form.owner} == ${screen.SCREEN_A.data.agree__when_0}"),
        ((("owner",), ("agree",)), "${screen.SCREEN_B.data.owner__val} == ${screen.SCREEN_B.data.agree__when_0}"),
    ],
)
def test_a_review_page_draws_a_conditional_booleans_line_only_when_its_page_showed_it(groups, condition: str):
    review = _review_of_conditional(_SHOWN_FOR_ANA, *groups, owner={"type": "string"})
    assert review["layout"]["children"][1] == {"type": "If", "condition": condition, "then": _AGREE_LINES}


@pytest.mark.parametrize(
    ("groups", "owner"),
    [((("owner", "agree"),), "SCREEN_A.form.owner"), ((("owner",), ("agree",)), "SCREEN_B.data.owner__val")],
)
def test_a_booleans_review_line_asks_whether_the_field_that_showed_it_was_filled(groups, owner: str):
    filled = {"visibleWhen": {"field": "owner", "notEmpty": True}}
    review = _review_of_conditional(filled, *groups, owner={"type": "string"})
    condition = f"${{screen.{owner}}} != ''"
    assert review["layout"]["children"][1] == {"type": "If", "condition": condition, "then": _AGREE_LINES}


def test_the_review_line_of_a_boolean_under_radio_is_left_out_with_its_question():
    review = _review_of_conditional(
        {**_SHOWN_FOR_ANA, "control": "radio"}, ("owner", "agree"), owner={"type": "string"}
    )
    shown = review["layout"]["children"][1]
    assert shown["condition"] == "${screen.SCREEN_A.form.owner} == ${screen.SCREEN_A.data.agree__when_0}"
    assert "else" not in shown
    assert [(line["text"], line["visible"]) for line in shown["then"]] == [
        ("Agree: Yes", "`${data.agree__val} == 'true'`"),
        ("Agree: No", "`${data.agree__val} == 'false'`"),
        ("Agree: ", "`${data.agree__val} == ''`"),
    ]


@pytest.mark.parametrize(("control", "count"), [({}, 2), ({"control": "radio"}, 3)])
def test_the_review_line_of_a_boolean_at_the_end_of_a_chain_nests_only_its_pages_ifs(control: dict, count: int):
    # Meta nests three Ifs at most, and refuses these comparisons joined by ``&&``.
    review = _review_of_conditional(
        {**control, "visibleWhen": {"field": "n", "notEmpty": True}},
        ("owner", "team", "n", "agree"),
        owner={"type": "string"},
        team={"type": "string", **_SHOWN_FOR_ANA},
        n={"type": "integer", "visibleWhen": {"field": "team", "notEmpty": True}},
    )
    nodes, conditions = [review["layout"]["children"][-2]], []
    while nodes[0]["type"] == "If":
        [node] = nodes
        conditions.append(node["condition"])
        nodes = node["then"]
    n = "${screen.SCREEN_A.form.n}"
    assert conditions == [
        "${screen.SCREEN_A.form.owner} == ${screen.SCREEN_A.data.team__when_0}",
        "${screen.SCREEN_A.form.team} != ''",
        f"({n} >= 0) || ({n} < 0)",
    ]
    assert [node["type"] for node in nodes] == ["TextBody"] * count
    assert all(node["visible"] for node in nodes)


_ANA = "${screen.SCREEN_A.form.owner} == ${screen.SCREEN_A.data.asked__when_0}"


def _review_lines_of(prop: dict, **fields: dict) -> list[dict]:
    # The review's components of ``asked``, the last field of a one-page form whose other fields draw one each.
    others = {"owner": {"type": "string"}, **fields}
    schema = {"type": "object", "properties": {**others, "asked": {"title": "Asked", **prop}}}
    pages = [*_keypad_pages((*others, "asked")), {"title": "Review", "elements": [], "kind": "review"}]
    return build_form_flow(schema, pages)[0]["screens"][-1]["layout"]["children"][len(others) : -1]


@pytest.mark.parametrize(
    "prop",
    [
        {"type": "string"},
        {"type": "string", "format": "date"},
        {"type": "string", "format": "time"},
        {"type": "integer"},
        {"type": "string", "enum": ["a", "b"]},
        {"type": "string", "enum": ["a", "b"], "control": "dropdown"},
        {"type": "string", "enum": ["a", "b"], "control": "chips"},
        {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}},
    ],
)
def test_a_review_page_draws_the_line_of_any_conditional_field_only_when_its_page_showed_it(prop: dict):
    [always] = _review_lines_of(prop)
    assert always["type"] != "If"
    condition = "${screen.SCREEN_A.form.owner} == ${screen.SCREEN_A.data.asked__when_0}"
    assert _review_lines_of({**prop, **_SHOWN_FOR_ANA}) == [{"type": "If", "condition": condition, "then": [always]}]


_SHOWN_FOR_TWO = {"visibleWhen": {"field": "owner", "in": ["Ana", "Ben"]}}


@pytest.mark.parametrize(
    ("prop", "read"), [({"type": "string"}, "asked__val"), ({"type": "string", "enum": ["a", "b"]}, "asked__picked_")]
)
def test_the_review_of_a_field_shown_for_several_values_draws_one_line_the_endpoint_shows(prop: dict, read: str):
    line = {"type": "TextBody", "text": f"`'Asked: ' ${{data.{read}}}`"}
    assert _review_lines_of({**prop, **_SHOWN_FOR_TWO}) == [
        {"type": "If", "condition": "${data.asked__shown_}", "then": [line]}
    ]


def test_only_a_review_page_declares_whether_a_field_shown_for_several_values_was_shown():
    follows = {"visibleWhen": {"field": "team", "notEmpty": True}}
    properties = {
        "owner": {"type": "string"},
        "team": {"type": "string", **_SHOWN_FOR_TWO},
        "asked": {"type": "string", **follows},
        "later": {"type": "string", **follows},
    }
    pages = [
        *_keypad_pages(("owner", "team", "asked"), ("later",)),
        {"title": "Review", "elements": [], "kind": "review"},
    ]
    screens = build_form_flow({"type": "object", "properties": properties}, pages)[0]["screens"]
    declared = [{key: decl for key, decl in s["data"].items() if key.endswith("__shown_")} for s in screens]
    boolean = {"type": "boolean", "__example__": False}
    assert declared == [{}, {}, {f"{name}__shown_": boolean for name in ("team", "asked", "later")}]


def test_a_review_page_counts_a_field_shown_for_many_values_once():
    values = [f"v{n}" for n in range(39)]
    plain = {f"f{n}": {"type": "string"} for n in range(10)}
    asked = {"type": "string", "visibleWhen": {"field": "owner", "in": values}}
    properties = {**plain, "owner": {"type": "string"}, "asked": asked}
    pages = [*_keypad_pages(tuple(plain), ("owner", "asked")), {"title": "Look", "elements": [], "kind": "review"}]
    screens = build_form_flow({"type": "object", "properties": properties}, pages)[0]["screens"]
    assert len(screens[-1]["layout"]["children"]) == 13


def _review_of_shown_for(value: str, asked: str = "asked", fields: dict[str, dict] | None = None) -> dict:
    shown = {"visibleWhen": {"field": "owner", "in": [value, "Ben"]}}
    properties = {"owner": {"type": "string"}, **(fields or {}), asked: {"type": "string", "enum": ["a", "b"], **shown}}
    pages = [*_keypad_pages(tuple(properties)), {"title": "Review", "elements": [], "kind": "review"}]
    return build_form_flow({"type": "object", "properties": properties}, pages)[0]["screens"][-1]


@pytest.mark.parametrize("word", ["Shown", "Picked"])
def test_the_review_pages_own_keys_leave_every_word_to_the_form(word: str):
    own = {f"asked__{word.lower()}": {"type": "string"}, f"asked__{word.lower()}_": {"type": "string"}}
    for review in (
        _review_of_shown_for(word),
        _review_of_shown_for("Ana", fields={"note": {"type": "string", "title": word}}),
        _review_of_shown_for("Ana", asked=word),
    ):
        assert review["layout"]["children"][-2]["condition"].endswith("__shown_}")
    review = _review_of_shown_for("Ana", fields=own)
    assert f"asked__{word.lower()}__" in review["data"]
    assert not set(own) & set(review["data"])
    drawn = review["layout"]["children"][-2]
    keys = (drawn["condition"], drawn["then"][0]["text"])
    assert any(f"${{data.asked__{word.lower()}__}}" in key for key in keys)


def test_the_review_of_an_endpoint_driven_form_compares_a_number_as_its_own_page_did():
    # The carrier of the number is a text there, and Meta refuses a comparison of two kinds.
    review = _review_of_conditional(
        {"visibleWhen": {"field": "n", "equals": 3}},
        ("n", "agree"),
        reactions={"field_changed": [], "page_advanced": ["0"], "submitted": False, "choices": []},
        n={"type": "integer"},
    )
    assert review["data"]["n__val"]["type"] == "string"
    assert review["layout"]["children"][1]["condition"] == (
        "${screen.SCREEN_A.form.n} == ${screen.SCREEN_A.data.agree__when_0}"
    )


_LINED_SCHEMA = {
    "type": "object",
    "properties": {
        "email": {"type": "string", "format": "email", "title": "Email"},
        "on": {"type": "string", "format": "date", "title": "On"},
        "code": {"type": "string", "pattern": "^[A-Z]{3}$", "title": "Code"},
    },
    "required": ["email", "on"],
}
_LINED_PAGES = [
    {"title": "One", "elements": [{"kind": "field", "name": "email"}], "kind": "input"},
    {"title": "Two", "elements": [{"kind": "field", "name": "on"}, {"kind": "field", "name": "code"}], "kind": "input"},
]


def test_an_ask_less_endpoint_form_declares_the_line_and_required_carriers_on_every_screen():
    flow_json, _ = build_form_flow(_LINED_SCHEMA, _LINED_PAGES, askless=True)
    assert flow_json.get("data_api_version")
    for screen in flow_json["screens"]:
        declared = screen["data"]
        for key in ("tai42_error_line", "tai42_update_failed", "email__required", "on__required"):
            assert declared[key]["type"] == "string", (screen["id"], key)
        assert "code__required" not in declared


def test_an_ask_endpoint_form_declares_no_line_or_required_carrier():
    flow_json, _ = build_form_flow(_LINED_SCHEMA, _LINED_PAGES)
    for screen in flow_json["screens"]:
        assert not any(key.startswith("tai42_") or key.endswith("__required") for key in screen["data"])


def test_build_flow_data_fills_the_line_and_required_carriers_of_an_ask_less_endpoint_form():
    data = build_flow_data(
        _LINED_SCHEMA,
        None,
        None,
        _LINED_PAGES,
        askless=True,
        field_required={"email": "We need your email"},
        form_lines={"error_line": "Please check the form"},
    )
    assert data["tai42_error_line"] == "Please check the form"
    assert data["tai42_update_failed"] == ""
    assert data["email__required"] == "We need your email"
    assert data["on__required"] == ""
    assert "code__required" not in data


def test_build_flow_data_carries_no_line_or_required_carrier_outside_an_ask_less_form():
    data = build_flow_data(
        _LINED_SCHEMA, None, None, _LINED_PAGES, field_required={"email": "x"}, form_lines={"error_line": "y"}
    )
    assert not any(key.startswith("tai42_") or key.endswith("__required") for key in data)


@pytest.mark.parametrize("carrier", ["tai42_error_line", "tai42_update_failed", "email__required"])
def test_an_endpoint_form_property_named_like_a_line_or_required_carrier_is_refused(carrier: str):
    schema = {**_LINED_SCHEMA, "properties": {**_LINED_SCHEMA["properties"], carrier: {"type": "string"}}}
    with pytest.raises(ChannelInputError, match=carrier):
        build_form_flow(schema, _LINED_PAGES)


# --- a two-picker range START on the END's screen fires the exchange that floors the END picker -------

_TWO_PICKER_PAGES = [
    {
        "title": "Dates",
        "elements": [{"kind": "field", "name": "start"}, {"kind": "field", "name": "end"}],
        "kind": "input",
    },
    {"title": "Review", "elements": [], "kind": "review"},
]


def test_a_same_screen_range_start_carries_the_field_changed_exchange_without_a_reaction():
    flow_json, _ = build_form_flow(_range_schema(), _TWO_PICKER_PAGES)
    action = _field_by_name(flow_json, "start")["on-select-action"]
    assert action["name"] == "data_exchange"
    assert action["payload"]["tai42_event"] == "field_changed"
    assert action["payload"]["tai42_field"] == "start"
    assert action["payload"]["end__floor"] == "${data.end__floor}"
    assert "on-select-action" not in _field_by_name(flow_json, "end")


def test_an_ask_less_form_keeps_the_range_starts_exchange():
    flow_json, _ = build_form_flow(_range_schema(), _TWO_PICKER_PAGES, askless=True)
    assert _field_by_name(flow_json, "start")["on-select-action"]["payload"]["tai42_field"] == "start"


def test_a_caller_reaction_on_the_range_start_shares_its_one_exchange():
    reactions = {"field_changed": ["start"], "page_advanced": [], "submitted": False, "choices": []}
    reacting, _ = build_form_flow(_range_schema(), _TWO_PICKER_PAGES, reactions=reactions)
    plain, _ = build_form_flow(_range_schema(), _TWO_PICKER_PAGES)
    assert _field_by_name(reacting, "start")["on-select-action"] == _field_by_name(plain, "start")["on-select-action"]


def test_a_range_start_on_an_earlier_screen_carries_no_exchange_of_its_own():
    pages = [
        {"title": "One", "elements": [{"kind": "field", "name": "start"}], "kind": "input"},
        {"title": "Two", "elements": [{"kind": "field", "name": "end"}], "kind": "input"},
    ]
    flow_json, _ = build_form_flow(_range_schema(), pages)
    assert "on-select-action" not in _field_by_name(flow_json, "start")
