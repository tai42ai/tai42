"""Schema → Block Kit mapping: the message button, the modal's views, the entries read
back from a payload, and every loud unmappable/cap failure."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_kit.interactions import RADIO_OPTION_THRESHOLD

from tai42_channel_slack.correlation import QuestionRecord, ViewLine, ViewRecord
from tai42_channel_slack.form_answer import field_block_id, split_block_id, taken_entries
from tai42_channel_slack.form_blocks import FIELD_ACTION_ID, FormSchemaError
from tai42_channel_slack.form_views import review_page, review_view, sent_view, unavailable_view, waiting_view
from tai42_channel_slack.forms import (
    BACK_ACTION_ID,
    FORM_OPEN_ACTION_ID,
    FORM_SUBMIT_CALLBACK_ID,
    build_message_blocks,
    decode_open_value,
    encode_open_value,
    fields_view,
    shown_fields,
    start_view,
    validate_form_schema,
)


def _question(
    schema: dict[str, Any],
    values: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    pages: list[dict[str, Any]] | None = None,
    *,
    question: str = "Q",
    reactions: dict[str, Any] | None = None,
    wording: dict[str, Any] | None = None,
    display: dict[str, Any] | None = None,
) -> QuestionRecord:
    return QuestionRecord(
        interaction_id="int-42",
        question=question,
        schema=schema,
        pages=pages,
        reactions=reactions,
        wording=wording,
        values=values or {},
        options=options or {},
        display=display or {},
        time_zone=None,
        timeout_at=datetime(2030, 1, 1, tzinfo=UTC),
        conversation=None,
        thread_key=None,
    )


def _opened(question: QuestionRecord, time_zone: str | None = None) -> ViewRecord:
    return start_view(question, view_id="V1", workspace_id="T1", time_zone=time_zone)


def _view(schema: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
    question = _question(schema, *args, **kwargs)
    return fields_view(question, _opened(question))


def _blocks(
    schema: dict[str, Any], *args: Any, field_wording: dict[str, Any] | None = None, **kwargs: Any
) -> list[Any]:
    """The form's own blocks in the fields view, the question's section apart."""
    wording = {"form": {"fields": field_wording}} if field_wording is not None else None
    return _view(schema, *args, wording=wording, **kwargs)["blocks"][1:]


def _review(
    schema: dict[str, Any], *args: Any, time_zone: str | None = None, form: dict[str, Any] | None = None, **kwargs: Any
) -> list[Any]:
    """The review page's blocks, its Back button apart."""
    question = _question(schema, *args, wording={"form": form} if form is not None else None, **kwargs)
    return review_view(question, _opened(question, time_zone))["blocks"][:-1]


def _by_field(blocks: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {split_block_id(block["block_id"])[0]: block for block in blocks if block["type"] == "input"}


def _taken(schema: dict[str, Any], state: dict[str, Any], time_zone: str | None = None) -> dict[str, Any]:
    question = _question(schema)
    drawn = {field_block_id(name, 0): block for name, block in state.items()}
    return taken_entries(question, _opened(question, time_zone), drawn)


def _mrkdwn(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text, "verbatim": True}}


_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "full_name": {"type": "string", "title": "Full name"},
        "tier": {"type": "string", "enum": ["gold", "silver"]},
        "subscribed": {"type": "boolean", "title": "Subscribed?"},
        "count": {"type": "integer"},
        "ratio": {"type": "number"},
    },
    "required": ["full_name", "tier"],
}


def test_message_blocks_carry_the_text_and_the_open_button():
    section, actions = build_message_blocks("Give us your *details*", "int-42", None, None)

    assert section == _mrkdwn("Give us your *details*")
    (button,) = actions["elements"]
    assert button["type"] == "button"
    assert button["action_id"] == FORM_OPEN_ACTION_ID
    assert decode_open_value(button["value"]) == ("int-42", None)
    assert button["text"] == {"type": "plain_text", "text": "Fill form"}


def test_the_fields_view_leads_with_the_question_and_carries_its_id():
    view = _view(_SCHEMA, question="Give us <your> details")

    assert view["type"] == "modal"
    assert view["callback_id"] == FORM_SUBMIT_CALLBACK_ID
    assert json.loads(view["private_metadata"]) == {"id": "int-42"}
    assert view["title"] == {"type": "plain_text", "text": "Please respond"}
    assert view["submit"] == {"type": "plain_text", "text": "Submit"}
    assert view["close"] == {"type": "plain_text", "text": "Cancel"}
    assert view["blocks"][0] == _mrkdwn("Give us &lt;your&gt; details")
    assert [b["block_id"] for b in view["blocks"][1:]] == [
        "full_name/0",
        "tier/0",
        "subscribed/0",
        "count/0",
        "ratio/0",
    ]


def test_modal_prefills_each_control_from_the_per_send_values():
    values = {"full_name": "Ada", "tier": "gold", "subscribed": True, "count": 3, "ratio": 1.5}
    by_id = _by_field(_blocks(_SCHEMA, values))

    assert by_id["full_name"]["element"]["initial_value"] == "Ada"
    assert by_id["count"]["element"]["initial_value"] == "3"
    assert by_id["ratio"]["element"]["initial_value"] == "1.5"
    # A select prefills its initial_option to the matching {text, value}.
    assert by_id["tier"]["element"]["initial_option"] == {
        "text": {"type": "plain_text", "text": "gold"},
        "value": "gold",
    }
    # The Yes/No radio prefills the "true" option for a boolean True.
    assert by_id["subscribed"]["element"]["initial_option"]["value"] == "true"


def test_per_send_options_build_a_labelled_choice_replacing_the_field_control():
    schema = {"type": "object", "properties": {"colour": {"type": "string", "title": "Colour"}}}
    options = {"colour": [{"value": "r", "label": "Red"}, {"value": "b", "label": "Blue"}]}
    (block,) = _blocks(schema, {}, options)

    element = block["element"]
    # 2 per-send options are at or below the threshold -> a radio group (a longer list is a select).
    assert element["type"] == "radio_buttons"
    # Labels shown, values submitted.
    assert element["options"] == [
        {"text": {"type": "plain_text", "text": "Red"}, "value": "r"},
        {"text": {"type": "plain_text", "text": "Blue"}, "value": "b"},
    ]


def test_long_per_send_option_list_renders_a_select_above_the_threshold():
    schema = {"type": "object", "properties": {"colour": {"type": "string"}}}
    options = {"colour": [{"value": f"c{i}"} for i in range(RADIO_OPTION_THRESHOLD + 1)]}
    (block,) = _blocks(schema, {}, options)
    assert block["element"]["type"] == "static_select"


_SELECT_SCHEMA = {"type": "object", "properties": {"colour": {"type": "string"}}}
_SELECT_OPTIONS = {"colour": [{"value": f"c{i}"} for i in range(RADIO_OPTION_THRESHOLD + 1)]}


def test_field_choice_label_draws_a_static_select_placeholder():
    (block,) = _blocks(_SELECT_SCHEMA, {}, _SELECT_OPTIONS, field_wording={"colour": {"choice_label": "Pick a colour"}})
    assert block["element"]["type"] == "static_select"
    assert block["element"]["placeholder"] == {"type": "plain_text", "text": "Pick a colour"}


def test_field_without_a_choice_label_draws_no_placeholder():
    (block,) = _blocks(_SELECT_SCHEMA, {}, _SELECT_OPTIONS)
    assert "placeholder" not in block["element"]


def test_multi_static_select_draws_the_choice_label_placeholder():
    schema = {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}}}}
    options = {"tags": [{"value": f"t{i}"} for i in range(RADIO_OPTION_THRESHOLD + 1)]}
    (block,) = _blocks(schema, {}, options, field_wording={"tags": {"choice_label": "Choose tags"}})
    assert block["element"]["type"] == "multi_static_select"
    assert block["element"]["placeholder"] == {"type": "plain_text", "text": "Choose tags"}


def test_radio_buttons_draw_no_placeholder_even_with_a_choice_label():
    # A short list renders as radio_buttons, which has no placeholder slot — the label draws none.
    options = {"colour": [{"value": "r"}, {"value": "b"}]}
    (block,) = _blocks(_SELECT_SCHEMA, {}, options, field_wording={"colour": {"choice_label": "Pick a colour"}})
    assert block["element"]["type"] == "radio_buttons"
    assert "placeholder" not in block["element"]


def test_checkboxes_draw_no_placeholder_even_with_a_choice_label():
    schema = {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}}}}
    options = {"tags": [{"value": "a"}, {"value": "b"}]}
    (block,) = _blocks(schema, {}, options, field_wording={"tags": {"choice_label": "Choose tags"}})
    assert block["element"]["type"] == "checkboxes"
    assert "placeholder" not in block["element"]


def test_field_choice_label_over_150_characters_is_refused():
    with pytest.raises(FormSchemaError, match=r"placeholder|150"):
        _blocks(_SELECT_SCHEMA, {}, _SELECT_OPTIONS, field_wording={"colour": {"choice_label": "x" * 151}})


def test_field_choice_label_of_exactly_150_characters_is_accepted():
    (block,) = _blocks(_SELECT_SCHEMA, {}, _SELECT_OPTIONS, field_wording={"colour": {"choice_label": "x" * 150}})
    assert block["element"]["placeholder"] == {"type": "plain_text", "text": "x" * 150}


def test_per_send_option_without_a_label_shows_its_value():
    schema = {"type": "object", "properties": {"colour": {"type": "string"}}}
    (block,) = _blocks(schema, {}, {"colour": [{"value": "r"}]})
    assert block["element"]["options"] == [{"text": {"type": "plain_text", "text": "r"}, "value": "r"}]


def test_per_send_options_prefilled_value_selects_the_matching_option():
    schema = {"type": "object", "properties": {"colour": {"type": "string"}}}
    options = {"colour": [{"value": "r", "label": "Red"}, {"value": "b", "label": "Blue"}]}
    (block,) = _blocks(schema, {"colour": "b"}, options)
    assert block["element"]["initial_option"] == {"text": {"type": "plain_text", "text": "Blue"}, "value": "b"}


def test_per_send_options_on_a_non_string_property_raise_naming_it():
    schema = {"type": "object", "properties": {"count": {"type": "integer"}}}
    with pytest.raises(FormSchemaError, match="count"):
        _blocks(schema, {}, {"count": [{"value": "1"}]})


@pytest.mark.parametrize("value", ["bronze", True])
def test_prefilled_select_value_not_among_options_raises_naming_it(value: Any):
    schema = {"type": "object", "properties": {"tier": {"type": "string", "enum": ["gold", "silver"]}}}
    with pytest.raises(FormSchemaError, match="tier"):
        _blocks(schema, {"tier": value})


def test_pages_render_as_titled_header_sections_in_one_modal():
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
    }
    pages = [
        {"title": "First", "elements": [{"kind": "field", "name": "a"}]},
        {"title": "Second", "elements": [{"kind": "field", "name": "b"}]},
    ]
    blocks = _blocks(schema, {}, {}, pages)

    kinds = [(b["type"], b.get("text", {}).get("text") or b.get("block_id")) for b in blocks]
    assert kinds == [("header", "First"), ("input", "a/0"), ("header", "Second"), ("input", "b/0")]


def test_pages_naming_an_unknown_property_raise():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    with pytest.raises(FormSchemaError, match="ghost"):
        _blocks(schema, {}, {}, [{"title": "P", "elements": [{"kind": "field", "name": "ghost"}]}])


def test_modal_blocks_map_each_supported_type():
    by_id = _by_field(_blocks(_SCHEMA))

    assert by_id["full_name"]["label"] == {"type": "plain_text", "text": "Full name"}
    assert by_id["full_name"]["element"] == {"type": "plain_text_input", "action_id": FIELD_ACTION_ID}

    tier = by_id["tier"]["element"]
    # A 2-option enum is at or below RADIO_OPTION_THRESHOLD, so it renders as a radio group.
    assert tier["type"] == "radio_buttons"
    assert tier["action_id"] == FIELD_ACTION_ID
    assert [o["value"] for o in tier["options"]] == ["gold", "silver"]
    assert tier["options"][0]["text"] == {"type": "plain_text", "text": "gold"}

    subscribed = by_id["subscribed"]["element"]
    assert subscribed["type"] == "radio_buttons"
    assert [o["value"] for o in subscribed["options"]] == ["true", "false"]
    assert [o["text"]["text"] for o in subscribed["options"]] == ["Yes", "No"]

    assert by_id["count"]["element"] == {
        "type": "number_input",
        "action_id": FIELD_ACTION_ID,
        "is_decimal_allowed": False,
    }
    assert by_id["ratio"]["element"]["is_decimal_allowed"] is True


_FORMAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "on": {"type": "string", "format": "date", "title": "On"},
        "at": {"type": "string", "format": "time", "title": "At"},
        "when": {"type": "string", "format": "date-time", "title": "When"},
    },
}


def test_date_format_renders_a_native_datepicker():
    element = _blocks(_FORMAT_SCHEMA)[0]["element"]
    assert element == {"type": "datepicker", "action_id": FIELD_ACTION_ID}


def test_time_format_renders_a_native_timepicker():
    element = _blocks(_FORMAT_SCHEMA)[1]["element"]
    assert element == {"type": "timepicker", "action_id": FIELD_ACTION_ID}


def test_date_time_format_renders_a_native_date_and_time_picker():
    element = _blocks(_FORMAT_SCHEMA)[2]["element"]
    assert element == {"type": "datetimepicker", "action_id": FIELD_ACTION_ID}


def test_a_date_time_prefill_rides_as_its_unix_seconds():
    element = _blocks(_FORMAT_SCHEMA, {"when": "2026-01-31T09:05:00+02:00"})[2]["element"]
    assert element["initial_date_time"] == 1769843100


@pytest.mark.parametrize("bad", ["2026-01-31T09:05:00", "2026-01-31", "soon", ""])
def test_a_date_time_prefill_naming_no_instant_is_refused_naming_the_field(bad):
    with pytest.raises(FormSchemaError, match="when"):
        _blocks(_FORMAT_SCHEMA, {"when": bad})


@pytest.mark.parametrize(
    ("zone", "written"), [("Asia/Jerusalem", "2026-01-31T09:05:00+02:00"), (None, "2026-01-31T07:05:00+00:00")]
)
def test_a_picked_date_and_time_is_the_instant_in_the_questions_zone(zone, written):
    state = {"when": {FIELD_ACTION_ID: {"type": "datetimepicker", "selected_date_time": 1769843100}}}
    assert _taken(_FORMAT_SCHEMA, state, zone) == {"when": written}


def test_a_date_and_time_left_empty_is_no_answer():
    state = {"when": {FIELD_ACTION_ID: {"type": "datetimepicker", "selected_date_time": None}}}
    assert _taken(_FORMAT_SCHEMA, state) == {"when": None}


def test_date_and_time_prefills_ride_the_native_initial_fields():
    by_id = _by_field(_blocks(_FORMAT_SCHEMA, {"on": "2026-01-31", "at": "09:05"}))
    assert by_id["on"]["element"]["initial_date"] == "2026-01-31"
    assert by_id["at"]["element"]["initial_time"] == "09:05"


@pytest.mark.parametrize("bad", ["2026/01/31", "31-01-2026", "2026-1-1", "2026-13-01", "not-a-date", ""])
def test_invalid_date_prefill_is_refused_naming_the_field(bad):
    with pytest.raises(FormSchemaError, match="on"):
        _blocks(_FORMAT_SCHEMA, {"on": bad})


@pytest.mark.parametrize("bad", ["09:05:00", "9:5", "24:00", "12:60", "0905", "noon", ""])
def test_invalid_time_prefill_is_refused_naming_the_field(bad):
    with pytest.raises(FormSchemaError, match="at"):
        _blocks(_FORMAT_SCHEMA, {"at": bad})


def test_time_prefill_with_seconds_is_refused_stating_slack_cannot_show_seconds():
    with pytest.raises(FormSchemaError, match="seconds"):
        _blocks(_FORMAT_SCHEMA, {"at": "09:05:30"})


def test_per_send_options_win_over_a_date_format_string():
    # A string with per-send options is a choice control regardless of its format.
    schema = {"type": "object", "properties": {"on": {"type": "string", "format": "date"}}}
    (block,) = _blocks(schema, {}, {"on": [{"value": "soon", "label": "Soon"}]})
    assert block["element"]["type"] == "radio_buttons"


def test_taken_entries_reads_date_and_time_pickers_unchanged():
    state = {
        "on": {FIELD_ACTION_ID: {"type": "datepicker", "selected_date": "2026-01-31"}},
        "at": {FIELD_ACTION_ID: {"type": "timepicker", "selected_time": "09:05"}},
    }
    answer = _taken(_FORMAT_SCHEMA, state)
    # The vendor's ISO strings return verbatim — no coercion.
    assert answer == {"on": "2026-01-31", "at": "09:05"}


@pytest.mark.parametrize(("kind", "key"), [("datepicker", "selected_date"), ("timepicker", "selected_time")])
def test_no_value_is_read_from_an_empty_picker(kind, key):
    state = {"on": {FIELD_ACTION_ID: {"type": kind, key: None}}}
    assert _taken({"type": "object", "properties": {"on": {"type": "string", "format": "date"}}}, state) == {"on": None}


_INPUT_MODE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "contact": {"type": "string", "inputMode": "email", "title": "Contact"},
        "site": {"type": "string", "inputMode": "url", "title": "Site"},
        "code": {"type": "string", "inputMode": "numeric"},
        "amount": {"type": "string", "inputMode": "decimal"},
        "line": {"type": "string", "inputMode": "tel"},
        "note": {"type": "string", "inputMode": "text"},
    },
}


def test_email_input_mode_renders_an_email_text_input():
    element = _blocks(_INPUT_MODE_SCHEMA)[0]["element"]
    assert element == {"type": "email_text_input", "action_id": FIELD_ACTION_ID}


def test_url_input_mode_renders_a_url_text_input():
    element = _blocks(_INPUT_MODE_SCHEMA)[1]["element"]
    assert element == {"type": "url_text_input", "action_id": FIELD_ACTION_ID}


@pytest.mark.parametrize("field", ["code", "amount", "line", "note"])
def test_numeric_decimal_tel_and_text_input_modes_render_a_plain_text_input(field):
    # Slack carries no numeric/phone keyboard hint on a text element, so numeric/decimal/tel
    # degrade to the plain text input (documented); text is the native mapping. All keep the
    # value exactly as typed.
    by_id = _by_field(_blocks(_INPUT_MODE_SCHEMA))
    assert by_id[field]["element"] == {"type": "plain_text_input", "action_id": FIELD_ACTION_ID}


def test_email_and_url_input_modes_prefill_their_initial_value():
    values = {"contact": "alice@example.com", "site": "https://example.com"}
    by_id = _by_field(_blocks(_INPUT_MODE_SCHEMA, values))
    assert by_id["contact"]["element"]["initial_value"] == "alice@example.com"
    assert by_id["site"]["element"]["initial_value"] == "https://example.com"


@pytest.mark.parametrize(
    ("name", "kind", "submitted"),
    [
        ("contact", "email_text_input", "alice@example.com"),
        ("site", "url_text_input", "https://example.com"),
    ],
)
def test_taken_entries_reads_back_email_and_url_text_inputs(name, kind, submitted):
    # The round-trip: a value submitted in Slack's own email/url text element must be read
    # back, not silently dropped. Without _raw_value admitting these element types the value
    # reads as None and the field vanishes from the answer.
    state = {name: {FIELD_ACTION_ID: {"type": kind, "value": submitted}}}
    assert _taken(_INPUT_MODE_SCHEMA, state) == {name: submitted}


@pytest.mark.parametrize(("kind", "name"), [("email_text_input", "contact"), ("url_text_input", "site")])
def test_no_value_is_read_from_an_empty_email_or_url_text_input(kind, name):
    state = {name: {FIELD_ACTION_ID: {"type": kind, "value": ""}}}
    assert _taken(_INPUT_MODE_SCHEMA, state) == {name: None}


def test_unsupported_input_mode_is_refused_naming_the_property():
    schema = {"type": "object", "properties": {"contact": {"type": "string", "inputMode": "voice"}}}
    with pytest.raises(FormSchemaError, match=r"contact.*inputMode"):
        _blocks(schema)


def test_email_input_mode_trigger_field_carries_dispatch_action_and_config():
    # An email field named as a reaction trigger dispatches like any other text input: the
    # block flags dispatch_action and the element carries the on-enter dispatch config.
    schema = {"type": "object", "properties": {"contact": {"type": "string", "inputMode": "email"}}}
    reactions = {"field_changed": ["contact"], "page_advanced": [], "submitted": False, "choices": []}
    (block,) = _blocks(schema, {}, None, None, reactions=reactions)
    assert block["dispatch_action"] is True
    assert block["element"]["dispatch_action_config"] == {"trigger_actions_on": ["on_enter_pressed"]}


# -- the single-line text input draws its declared length bounds ------------------


def test_single_line_string_draws_its_declared_max_and_min_length():
    # A plain single-line string draws maxLength/minLength as Slack's max_length/min_length,
    # the same bounds the multi-line textarea draws — on the ordinary plain_text_input.
    schema = {"type": "object", "properties": {"full_name": {"type": "string", "maxLength": 80, "minLength": 2}}}
    element = _blocks(schema)[0]["element"]
    assert element["type"] == "plain_text_input"
    assert "multiline" not in element
    assert element["max_length"] == 80
    assert element["min_length"] == 2


def test_single_line_string_max_length_above_slacks_3000_cap_is_refused_naming_the_property():
    # The same loud refusal the multi-line textarea path raises: Slack caps
    # plain_text_input.max_length at 3000, so a larger declared maxLength cannot be drawn and
    # is refused at build, never silently truncated.
    schema = {"type": "object", "properties": {"full_name": {"type": "string", "maxLength": 3001}}}
    with pytest.raises(FormSchemaError, match=r"full_name.*3000"):
        _blocks(schema)


@pytest.mark.parametrize("mode", ["numeric", "decimal", "tel", "text"])
def test_degraded_text_input_modes_draw_their_length_bounds(mode):
    # numeric/decimal/tel/text all draw a plain_text_input, which carries Slack's length bounds.
    schema = {"type": "object", "properties": {"code": {"type": "string", "inputMode": mode, "maxLength": 20}}}
    element = _blocks(schema)[0]["element"]
    assert element["type"] == "plain_text_input"
    assert element["max_length"] == 20


@pytest.mark.parametrize("mode", ["email", "url"])
def test_email_and_url_inputs_carry_no_slack_length_bound(mode):
    # Slack's email_text_input/url_text_input accept no max_length/min_length, so a declared
    # bound is not drawn on them — it stays enforced at the answer door, never silently dropped.
    schema = {"type": "object", "properties": {"contact": {"type": "string", "inputMode": mode, "maxLength": 50}}}
    element = _blocks(schema)[0]["element"]
    assert "max_length" not in element
    assert "min_length" not in element


# -- control: chips → the default choice control (the named Slack degrade) --------


def test_chips_on_a_short_string_enum_degrades_to_a_radio_group():
    # Slack has no chip input, so control:chips on a single-choice string draws the default
    # choice control — a radio group at or below the threshold (the documented degrade).
    schema = {
        "type": "object",
        "properties": {"tier": {"type": "string", "enum": ["gold", "silver"], "control": "chips"}},
    }
    element = _blocks(schema)[0]["element"]
    assert element["type"] == "radio_buttons"
    assert [o["value"] for o in element["options"]] == ["gold", "silver"]


def test_chips_on_a_long_string_enum_degrades_to_a_static_select():
    enum = [f"c{i}" for i in range(RADIO_OPTION_THRESHOLD + 1)]
    schema = {"type": "object", "properties": {"tier": {"type": "string", "enum": enum, "control": "chips"}}}
    element = _blocks(schema)[0]["element"]
    assert element["type"] == "static_select"


def test_chips_on_a_short_array_enum_degrades_to_a_checkbox_group():
    schema = {
        "type": "object",
        "properties": {"tags": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}, "control": "chips"}},
    }
    element = _blocks(schema)[0]["element"]
    assert element["type"] == "checkboxes"
    assert [o["value"] for o in element["options"]] == ["a", "b"]


def test_chips_on_a_long_array_enum_degrades_to_a_multi_static_select():
    enum = [f"c{i}" for i in range(RADIO_OPTION_THRESHOLD + 1)]
    schema = {
        "type": "object",
        "properties": {"tags": {"type": "array", "items": {"type": "string", "enum": enum}, "control": "chips"}},
    }
    element = _blocks(schema)[0]["element"]
    assert element["type"] == "multi_static_select"


def test_chips_with_per_send_options_degrades_to_a_labelled_choice_control():
    # A per-send option list on a chips string still degrades to the choice control (its
    # labels shown, values submitted), replacing the schema enum as it does for any choice.
    schema = {"type": "object", "properties": {"tier": {"type": "string", "enum": ["x"], "control": "chips"}}}
    options = {"tier": [{"value": "g", "label": "Gold"}]}
    element = _blocks(schema, None, options)[0]["element"]
    assert element["type"] == "radio_buttons"
    assert element["options"] == [{"text": {"type": "plain_text", "text": "Gold"}, "value": "g"}]


# -- control: dropdown → a select menu at any list length -------------------------


def test_dropdown_on_a_short_string_enum_draws_a_static_select():
    prop = {"type": "string", "enum": ["gold", "silver"], "control": "dropdown"}
    element = _blocks({"type": "object", "properties": {"tier": prop}})[0]["element"]
    assert element["type"] == "static_select"
    assert [o["value"] for o in element["options"]] == ["gold", "silver"]


def test_dropdown_on_a_short_array_enum_draws_a_multi_static_select():
    prop = {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}, "control": "dropdown"}
    element = _blocks({"type": "object", "properties": {"tags": prop}})[0]["element"]
    assert element["type"] == "multi_static_select"
    assert [o["value"] for o in element["options"]] == ["a", "b"]


def test_dropdown_on_a_short_list_carries_its_placeholder_and_prefill():
    prop = {"type": "string", "enum": ["x"], "control": "dropdown"}
    options = {"tier": [{"value": "g", "label": "Gold"}, {"value": "s", "label": "Silver"}]}
    schema = {"type": "object", "properties": {"tier": prop}}
    words = {"tier": {"choice_label": "Pick a tier"}}
    element = _blocks(schema, {"tier": "s"}, options, field_wording=words)[0]["element"]
    assert element["type"] == "static_select"
    assert element["placeholder"] == {"type": "plain_text", "text": "Pick a tier"}
    assert element["initial_option"]["value"] == "s"


# -- control: radio → round buttons at any list length ------------------------------


def _codes(count: int) -> list[str]:
    return [f"c{n}" for n in range(count)]


def test_radio_draws_radio_buttons_past_the_threshold():
    prop = {"type": "string", "enum": _codes(10), "control": "radio"}
    element = _blocks({"type": "object", "properties": {"tier": prop}})[0]["element"]
    assert element["type"] == "radio_buttons"
    assert len(element["options"]) == 10


def test_radio_past_slacks_cap_is_refused():
    schema = {"type": "object", "properties": {"tier": {"type": "string", "enum": _codes(12), "control": "radio"}}}
    refusal = "property 'tier' has control 'radio' with 12 options; Slack draws at most 10 radio buttons"
    with pytest.raises(FormSchemaError, match=refusal):
        validate_form_schema(schema, "Which?", ())
    sent = {"type": "object", "properties": {"tier": {"type": "string", "control": "radio"}}}
    with pytest.raises(FormSchemaError, match=refusal):
        _blocks(sent, None, {"tier": [{"value": code} for code in _codes(12)]})


@pytest.mark.parametrize("control", ["chips", "dropdown", "radio"])
def test_the_ask_time_check_admits_a_list_that_comes_with_the_send(control: str):
    schema = {"type": "object", "properties": {"tier": {"type": "string", "control": control}}}
    validate_form_schema(schema, "Which?", {"tier"})


@pytest.mark.parametrize("control", ["chips", "dropdown", "radio"])
def test_choice_control_without_a_choice_list_is_refused(control: str):
    schema = {"type": "object", "properties": {"tier": {"type": "string", "control": control}}}
    with pytest.raises(FormSchemaError, match=f"'tier' has control '{control}' and no choice list"):
        _blocks(schema)


# -- control: radio on a boolean → its two words ------------------------------------


def test_a_boolean_under_radio_is_the_radio_a_boolean_always_is():
    schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}, "sure": {"type": "boolean", "control": "radio"}},
    }
    validate_form_schema(schema, "Sure?", ())
    plain, radio = (block["element"] for block in _blocks(schema, {"ok": True, "sure": True}))
    assert radio == plain
    assert [option["text"]["text"] for option in radio["options"]] == ["Yes", "No"]
    assert radio["initial_option"]["value"] == "true"


# -- named choices → the name shown, the value submitted ---------------------------


def test_named_choices_show_their_names_and_submit_their_values():
    named = [{"const": "IL", "title": "Israel"}, {"const": "FR", "title": "France", "description": "Mainland"}]
    schema = {
        "type": "object",
        "properties": {
            "one": {"type": "string", "oneOf": named},
            "many": {"type": "array", "items": {"type": "string", "oneOf": named}},
        },
    }
    validate_form_schema(schema, "Which?", ())
    drawn = [
        {"text": {"type": "plain_text", "text": "Israel"}, "value": "IL"},
        {
            "text": {"type": "plain_text", "text": "France"},
            "value": "FR",
            "description": {"type": "plain_text", "text": "Mainland"},
        },
    ]
    one, many = (block["element"] for block in _blocks(schema, {"one": "FR"}))
    assert (one["type"], one["options"], one["initial_option"]) == ("radio_buttons", drawn, drawn[1])
    assert (many["type"], many["options"]) == ("checkboxes", drawn)


# -- control: textarea → a multi-line text input with its drawn length bounds -----


def test_textarea_renders_a_multiline_plain_text_input():
    schema = {"type": "object", "properties": {"notes": {"type": "string", "control": "textarea"}}}
    element = _blocks(schema)[0]["element"]
    assert element == {"type": "plain_text_input", "action_id": FIELD_ACTION_ID, "multiline": True}


def test_textarea_draws_its_declared_max_and_min_length():
    schema = {
        "type": "object",
        "properties": {"notes": {"type": "string", "control": "textarea", "maxLength": 500, "minLength": 10}},
    }
    element = _blocks(schema)[0]["element"]
    assert element["multiline"] is True
    assert element["max_length"] == 500
    assert element["min_length"] == 10


def test_textarea_max_length_above_slacks_3000_cap_is_refused_naming_the_property():
    # Slack caps plain_text_input.max_length at 3000; a larger declared maxLength is a loud
    # refusal at build, never a silent truncation of the author's bound.
    schema = {"type": "object", "properties": {"notes": {"type": "string", "control": "textarea", "maxLength": 3001}}}
    with pytest.raises(FormSchemaError, match=r"notes.*3000"):
        _blocks(schema)


def test_textarea_with_per_send_options_degrades_to_the_choice_control():
    # A per-send choice list wins over the text area for this send (the documented precedence
    # a format already has) — the field draws the default choice control.
    schema = {"type": "object", "properties": {"notes": {"type": "string", "control": "textarea"}}}
    options = {"notes": [{"value": "yes", "label": "Yes"}]}
    element = _blocks(schema, None, options)[0]["element"]
    assert element["type"] == "radio_buttons"


def test_unsupported_control_is_refused_naming_the_property():
    schema = {"type": "object", "properties": {"notes": {"type": "string", "control": "slider"}}}
    with pytest.raises(FormSchemaError, match=r"notes.*control"):
        _blocks(schema)


# -- the modal's submit / close / title, and the message's open button ------------

_PAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"full_name": {"type": "string"}, "tier": {"type": "string"}},
}


def test_submit_reads_the_last_pages_button_label():
    pages = [
        {"title": "You", "elements": [{"kind": "field", "name": "full_name"}], "button_label": "Keep going"},
        {"title": "Done", "elements": [{"kind": "field", "name": "tier"}], "button_label": "Send it"},
    ]
    view = _view(_PAGE_SCHEMA, None, None, pages)
    assert view["submit"] == {"type": "plain_text", "text": "Send it"}


def test_submit_defaults_when_the_last_page_sets_no_button_label():
    pages = [{"title": "You", "elements": [{"kind": "field", "name": "full_name"}, {"kind": "field", "name": "tier"}]}]
    view = _view(_PAGE_SCHEMA, None, None, pages)
    assert view["submit"] == {"type": "plain_text", "text": "Submit"}


def test_submit_defaults_without_pages():
    view = _view(_PAGE_SCHEMA)
    assert view["submit"] == {"type": "plain_text", "text": "Submit"}


def test_submit_label_over_24_characters_is_refused():
    pages = [
        {
            "title": "Done",
            "elements": [{"kind": "field", "name": "full_name"}, {"kind": "field", "name": "tier"}],
            "button_label": "x" * 25,
        }
    ]
    with pytest.raises(FormSchemaError, match=r"submit|24"):
        _view(_PAGE_SCHEMA, None, None, pages)


def test_close_reads_the_cancel_label_else_the_default():
    view = _view(_PAGE_SCHEMA, wording={"form": {"cancel": "Not now"}})
    assert view["close"] == {"type": "plain_text", "text": "Not now"}
    assert _view(_PAGE_SCHEMA)["close"] == {"type": "plain_text", "text": "Cancel"}


def test_cancel_label_over_24_characters_is_refused():
    with pytest.raises(FormSchemaError, match=r"cancel|close|24"):
        _view(_PAGE_SCHEMA, wording={"form": {"cancel": "x" * 25}})


def test_title_reads_the_form_title_else_the_default():
    view = _view(_PAGE_SCHEMA, wording={"form": {"title": "Tell us about you"}})
    assert view["title"] == {"type": "plain_text", "text": "Tell us about you"}
    assert _view(_PAGE_SCHEMA)["title"] == {"type": "plain_text", "text": "Please respond"}


def test_form_title_over_24_characters_is_refused():
    with pytest.raises(FormSchemaError, match=r"title|24"):
        _view(_PAGE_SCHEMA, wording={"form": {"title": "x" * 25}})


def test_submit_reads_the_form_submit_on_a_page_less_form():
    # A form with NO pages has no page label, so the modal's submit takes the caller's
    # ``wording.form.submit`` when set, the default otherwise.
    view = _view(_PAGE_SCHEMA, wording={"form": {"submit": "Send it"}})
    assert view["submit"] == {"type": "plain_text", "text": "Send it"}


def test_page_less_form_submit_over_24_characters_is_refused():
    with pytest.raises(FormSchemaError, match=r"submit|24"):
        _view(_PAGE_SCHEMA, wording={"form": {"submit": "x" * 25}})


def test_paged_form_submit_takes_the_last_page_label_not_the_form_submit():
    # With pages present the terminal button is the LAST page's button_label; a page-less
    # ``form.submit`` is refused beside pages at the ask door, so it never reaches here, and
    # the page label wins regardless.
    pages = [
        {
            "title": "Done",
            "elements": [{"kind": "field", "name": "full_name"}, {"kind": "field", "name": "tier"}],
            "button_label": "Finish",
        }
    ]
    view = _view(_PAGE_SCHEMA, None, None, pages, wording={"form": {"submit": "ignored"}})
    assert view["submit"] == {"type": "plain_text", "text": "Finish"}


def test_open_button_reads_the_open_label():
    _section, actions = build_message_blocks("Q", "int-1", "Start here", None)
    assert actions["elements"][0]["text"] == {"type": "plain_text", "text": "Start here"}


def test_open_label_over_75_characters_is_refused():
    with pytest.raises(FormSchemaError, match=r"open button label.*75"):
        build_message_blocks("Q", "int-1", "x" * 76, None)


def test_required_fields_have_no_optional_flag_others_do():
    by_id = _by_field(_blocks(_SCHEMA))

    assert "optional" not in by_id["full_name"]  # required
    assert "optional" not in by_id["tier"]  # required
    assert by_id["subscribed"]["optional"] is True
    assert by_id["count"]["optional"] is True


def test_label_defaults_to_the_property_name_without_a_title():
    by_id = _by_field(_blocks(_SCHEMA))
    assert by_id["count"]["label"] == {"type": "plain_text", "text": "count"}


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param({"type": "array", "properties": {"a": {"type": "string"}}}, id="top-level-not-object"),
        pytest.param({"type": "object", "properties": {}}, id="empty-properties"),
        pytest.param({"type": "object"}, id="no-properties"),
        pytest.param(
            {"type": "object", "properties": {"a": {"type": "string"}}, "required": "a"}, id="required-not-list"
        ),
    ],
)
def test_malformed_schema_shape_raises(schema):
    with pytest.raises(FormSchemaError):
        _blocks(schema)


def test_unsupported_property_type_raises_naming_property():
    schema = {"type": "object", "properties": {"payload": {"type": "object"}}}
    with pytest.raises(FormSchemaError, match=r"payload.*unsupported type"):
        _blocks(schema)


def test_array_without_string_items_is_refused_naming_property():
    # An array whose items are not strings has no Block Kit control — refused naming it.
    schema = {"type": "object", "properties": {"payload": {"type": "array"}}}
    with pytest.raises(FormSchemaError, match=r"payload.*array of strings"):
        _blocks(schema)


def test_enum_must_be_a_non_empty_list():
    schema = {"type": "object", "properties": {"tier": {"type": "string", "enum": "gold"}}}
    with pytest.raises(FormSchemaError, match=r"tier.*enum"):
        _blocks(schema)


def test_non_object_property_raises_naming_property():
    schema = {"type": "object", "properties": {"tier": "nope"}}
    with pytest.raises(FormSchemaError, match=r"tier.*must be an object"):
        _blocks(schema)


def test_over_long_label_is_a_loud_cap_error():
    schema = {"type": "object", "properties": {"note": {"type": "string", "title": "x" * 2001}}}
    with pytest.raises(FormSchemaError, match="label exceeds"):
        _blocks(schema)


def test_over_long_enum_option_is_a_loud_cap_error():
    schema = {"type": "object", "properties": {"tier": {"type": "string", "enum": ["y" * 76]}}}
    with pytest.raises(FormSchemaError, match="exceeds 75 characters"):
        _blocks(schema)


def test_too_many_options_is_a_loud_cap_error():
    schema = {"type": "object", "properties": {"tier": {"type": "string", "enum": [str(i) for i in range(101)]}}}
    with pytest.raises(FormSchemaError, match="options exceed 100"):
        _blocks(schema)


def test_a_long_question_is_drawn_whole_in_the_message_and_the_modal():
    question = "word " * 1000
    sections = [b for b in build_message_blocks(question, "int-1", None, None) if b["type"] == "section"]
    assert [len(section["text"]["text"]) <= 3000 for section in sections] == [True, True]
    assert " ".join(section["text"]["text"] for section in sections) == question
    drawn = [b for b in _view(_SCHEMA, question=question)["blocks"] if b["type"] == "section"]
    assert drawn == sections
    validate_form_schema(_SCHEMA, question, ())


def test_too_many_blocks_is_a_loud_cap_error():
    schema = {"type": "object", "properties": {f"f{i}": {"type": "string"} for i in range(100)}}
    # 1 question section + 100 inputs = 101 blocks > the 100-block modal cap.
    with pytest.raises(FormSchemaError, match="modal exceeds 100 blocks"):
        _view(schema)


def test_the_block_cap_counts_the_fields_a_condition_hides():
    hidden = {"type": "string", "visibleWhen": {"field": "f0", "equals": "a"}}
    schema = {"type": "object", "properties": {"f0": {"type": "string"}, **{f"f{i}": hidden for i in range(1, 100)}}}
    with pytest.raises(FormSchemaError, match="modal exceeds 100 blocks"):
        _view(schema)


def test_a_line_that_takes_the_view_past_the_block_cap_is_refused():
    schema = {"type": "object", "properties": {f"f{i}": {"type": "string"} for i in range(99)}}
    question = _question(schema)
    view = _opened(question)
    fields_view(question, view)
    with pytest.raises(FormSchemaError, match="modal exceeds 100 blocks"):
        fields_view(question, replace(view, lines=(ViewLine(field="f0", text="no", about="f0", painted=None),)))


def test_the_open_value_carries_the_id_and_the_callers_unavailable_line():
    value = encode_open_value("int-1", "הטופס כבר לא זמין")
    assert "הטופס" in value
    assert decode_open_value(value) == ("int-1", "הטופס כבר לא זמין")


def test_the_open_value_is_measured_in_characters_against_slacks_cap():
    room = 2000 - len(encode_open_value("int-1", ""))
    assert len(encode_open_value("int-1", "ש" * room)) == 2000
    with pytest.raises(FormSchemaError, match="open button value exceeds 2000"):
        build_message_blocks("q", "int-1", None, "ש" * (room + 1))


def _state() -> dict[str, Any]:
    return {
        "full_name": {FIELD_ACTION_ID: {"type": "plain_text_input", "value": "Alice"}},
        "tier": {FIELD_ACTION_ID: {"type": "static_select", "selected_option": {"value": "gold"}}},
        "subscribed": {FIELD_ACTION_ID: {"type": "radio_buttons", "selected_option": {"value": "false"}}},
        "count": {FIELD_ACTION_ID: {"type": "number_input", "value": "7"}},
        "ratio": {FIELD_ACTION_ID: {"type": "number_input", "value": "1.5"}},
    }


def test_taken_entries_coerces_each_type():
    answer = _taken(_SCHEMA, _state())
    assert answer == {"full_name": "Alice", "tier": "gold", "subscribed": False, "count": 7, "ratio": 1.5}
    assert isinstance(answer["count"], int)
    assert isinstance(answer["ratio"], float)
    assert answer["subscribed"] is False


def test_taken_entries_true_boolean():
    state = _state()
    state["subscribed"][FIELD_ACTION_ID]["selected_option"]["value"] = "true"
    assert _taken(_SCHEMA, state)["subscribed"] is True


def test_an_emptied_field_is_taken_as_none_and_one_not_in_the_payload_not_at_all():
    state = _state()
    state["count"][FIELD_ACTION_ID]["value"] = ""
    del state["ratio"]
    taken = _taken(_SCHEMA, state)
    assert taken["count"] is None
    assert "ratio" not in taken


def test_an_unfilled_select_is_taken_as_none():
    state = _state()
    state["tier"][FIELD_ACTION_ID] = {"type": "static_select", "selected_option": None}
    assert _taken(_SCHEMA, state)["tier"] is None


def test_taken_entries_uncoercible_integer_is_forwarded_raw():
    # A string that is no integer literal cannot be lifted to ``integer``; it is
    # forwarded as submitted so the answer door rejects it against the schema.
    state = _state()
    state["count"][FIELD_ACTION_ID]["value"] = "not-a-number"
    assert _taken(_SCHEMA, state)["count"] == "not-a-number"


def test_taken_entries_uncoercible_number_is_forwarded_raw():
    # A non-numeric string cannot be lifted to ``number``; it is forwarded as
    # submitted so the answer door rejects it against the schema.
    state = _state()
    state["ratio"][FIELD_ACTION_ID]["value"] = "abc"
    assert _taken(_SCHEMA, state)["ratio"] == "abc"


@pytest.mark.parametrize("literal", ["1e999", "nan"])
def test_taken_entries_non_finite_number_is_forwarded_raw(literal):
    # A non-finite float passes jsonschema's type:number and serializes to null;
    # the string does not pass, so it is forwarded for the answer door to reject.
    state = _state()
    state["ratio"][FIELD_ACTION_ID]["value"] = literal
    assert _taken(_SCHEMA, state)["ratio"] == literal


def test_taken_entries_unrecognized_boolean_is_forwarded_raw():
    # A string that is neither "true" nor "false" cannot be lifted to ``boolean``;
    # it is forwarded as submitted so the answer door rejects it against the schema.
    state = _state()
    state["subscribed"][FIELD_ACTION_ID]["selected_option"]["value"] = "maybe"
    assert _taken(_SCHEMA, state)["subscribed"] == "maybe"


def test_an_entry_of_no_kind_the_modal_draws_is_no_value():
    state = _state()
    state["full_name"] = {}  # no action entry at all
    # An element kind this reader does not handle (the plugin never emits a checkbox group)
    # yields no value, never a guess.
    state["count"][FIELD_ACTION_ID] = {"type": "checkboxes", "selected_options": []}
    taken = _taken(_SCHEMA, state)
    assert taken["full_name"] is None
    assert taken["count"] is None


# -- E: multiple choice (array) + the radio/select threshold --------------------------------


def _array_schema(enum: list[str] | None = None) -> dict[str, Any]:
    items: dict[str, Any] = {"type": "string"}
    if enum is not None:
        items["enum"] = enum
    return {"type": "object", "properties": {"tags": {"type": "array", "items": items, "title": "Tags"}}}


def test_short_array_enum_renders_checkboxes():
    (block,) = _blocks(_array_schema(["a", "b", "c"]))
    assert block["element"]["type"] == "checkboxes"
    assert [o["value"] for o in block["element"]["options"]] == ["a", "b", "c"]


def test_long_array_enum_renders_multi_static_select():
    (block,) = _blocks(_array_schema([str(i) for i in range(RADIO_OPTION_THRESHOLD + 1)]))
    assert block["element"]["type"] == "multi_static_select"


def test_free_array_renders_a_multiline_text_input():
    (block,) = _blocks(_array_schema())
    assert block["element"] == {"type": "plain_text_input", "action_id": FIELD_ACTION_ID, "multiline": True}


def test_array_per_send_options_build_a_multiple_choice_control():
    schema = {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}}}}
    options = {"tags": [{"value": "r", "label": "Red"}, {"value": "b", "label": "Blue"}]}
    (block,) = _blocks(schema, {}, options)
    assert block["element"]["type"] == "checkboxes"
    assert block["element"]["options"] == [
        {"text": {"type": "plain_text", "text": "Red"}, "value": "r"},
        {"text": {"type": "plain_text", "text": "Blue"}, "value": "b"},
    ]


def test_taken_entries_returns_a_list_for_a_multi_select_field():
    schema = _array_schema(["a", "b", "c"])
    state = {"tags": {FIELD_ACTION_ID: {"type": "checkboxes", "selected_options": [{"value": "a"}, {"value": "c"}]}}}
    assert _taken(schema, state) == {"tags": ["a", "c"]}


def test_taken_entries_returns_a_list_from_a_free_array_text_area():
    schema = _array_schema()
    state = {"tags": {FIELD_ACTION_ID: {"type": "plain_text_input", "value": "one\n two \n\nthree"}}}
    # One entry per non-blank line, each trimmed.
    assert _taken(schema, state) == {"tags": ["one", "two", "three"]}


def test_no_value_is_read_from_an_empty_multi_select():
    schema = _array_schema(["a", "b"])
    state = {"tags": {FIELD_ACTION_ID: {"type": "multi_static_select", "selected_options": []}}}
    assert _taken(schema, state) == {"tags": None}


def test_multi_select_prefill_rides_initial_options():
    schema = _array_schema(["a", "b", "c"])
    (block,) = _blocks(schema, {"tags": ["a", "c"]})
    assert block["element"]["initial_options"] == [
        {"text": {"type": "plain_text", "text": "a"}, "value": "a"},
        {"text": {"type": "plain_text", "text": "c"}, "value": "c"},
    ]


def test_multi_select_prefill_value_not_among_options_raises_naming_it():
    with pytest.raises(FormSchemaError, match="tags"):
        _blocks(_array_schema(["a", "b"]), {"tags": ["z"]})


def test_free_array_prefill_joins_one_entry_per_line():
    (block,) = _blocks(_array_schema(), {"tags": ["x", "y"]})
    assert block["element"]["initial_value"] == "x\ny"


# -- C: dates are bare pickers (bounds enforced on submit, never drawn) ----------------------


def test_bounded_date_renders_a_bare_datepicker_no_control_bounds():
    # Slack's datepicker draws no min/max/disabled; the declared bound is enforced on submit.
    schema = {
        "type": "object",
        "properties": {"on": {"type": "string", "format": "date", "minDate": "2026-01-01", "maxDate": "2026-12-31"}},
    }
    (block,) = _blocks(schema)
    assert block["element"] == {"type": "datepicker", "action_id": FIELD_ACTION_ID}


def test_date_range_renders_two_bare_datepickers():
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start", "minDays": 1, "maxDays": 30},
        },
    }
    by_id = {name: block["element"] for name, block in _by_field(_blocks(schema)).items()}
    assert by_id["start"] == {"type": "datepicker", "action_id": FIELD_ACTION_ID}
    assert by_id["end"] == {"type": "datepicker", "action_id": FIELD_ACTION_ID}


# -- D: display blocks + review step ---------------------------------------------------------


def test_display_elements_draw_in_their_place_among_the_fields():
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string", "title": "A"}, "b": {"type": "string", "title": "B"}},
    }
    pages = [
        {
            "title": "Intro",
            "elements": [
                {"kind": "heading", "text": "Welcome"},
                {"kind": "field", "name": "a"},
                {"kind": "body", "text": "Between"},
                {"kind": "field", "name": "b"},
                {"kind": "image", "src": "https://x/y.png", "alt": "logo"},
            ],
        },
    ]
    blocks = _blocks(schema, {"a": "x"}, None, pages)
    assert [b["type"] for b in blocks] == ["header", "header", "input", "section", "input", "image"]
    assert blocks[3]["text"]["text"] == "Between"
    assert blocks[5] == {"type": "image", "image_url": "https://x/y.png", "alt_text": "logo"}


_REVIEWED: dict[str, Any] = {
    "type": "object",
    "properties": {"name": {"type": "string", "title": "Name"}, "note": {"type": "string"}},
}
_REVIEW_PAGES: list[dict[str, Any]] = [
    {"title": "Fill", "elements": [{"kind": "field", "name": "name"}, {"kind": "field", "name": "note"}]},
    {
        "title": "Review",
        "kind": "review",
        "elements": [{"kind": "body", "text": "Confirm below"}, {"kind": "body", "slot": "total"}],
        "button_label": "Send it",
    },
]


def test_the_review_is_a_view_of_its_own_with_the_entered_values_and_a_back_button():
    question = _question(_REVIEWED, None, None, _REVIEW_PAGES, wording={"form": {"title": "Your details"}})
    opened = _opened(question)
    view = review_view(question, replace(opened, values={"name": "Ada <a@x.y>"}, display={"total": 42}))
    assert view["blocks"] == [
        {"type": "header", "text": {"type": "plain_text", "text": "Review"}},
        _mrkdwn("Confirm below"),
        _mrkdwn("42"),
        _mrkdwn("*Name*: Ada &lt;a@x.y&gt;"),
        {
            "type": "actions",
            "elements": [
                {"type": "button", "action_id": BACK_ACTION_ID, "text": {"type": "plain_text", "text": "Back"}}
            ],
        },
    ]
    assert view["title"]["text"] == "Your details"
    assert view["submit"]["text"] == "Send it"
    assert view["callback_id"] == FORM_SUBMIT_CALLBACK_ID


def test_the_fields_view_of_a_form_with_a_review_page_draws_no_review():
    drawn = _blocks(_REVIEWED, None, None, _REVIEW_PAGES)
    assert [b.get("block_id") or b["text"]["text"] for b in drawn] == ["Fill", "name/0", "note/0"]


def test_the_back_button_takes_the_callers_word_within_slacks_cap():
    question = _question(_REVIEWED, None, None, _REVIEW_PAGES, wording={"form": {"back": "חזרה"}})
    assert review_view(question, _opened(question))["blocks"][-1]["elements"][0]["text"]["text"] == "חזרה"
    long = replace(question, wording={"form": {"back": "x" * 76}})
    with pytest.raises(FormSchemaError, match=r"back button label.*75"):
        review_view(long, _opened(long))


def test_the_review_leaves_out_a_field_its_values_hide_and_one_left_empty():
    pages = [
        {"title": "Fill", "elements": [{"kind": "field", "name": name} for name in ("kind", "detail", "tags")]},
        {"title": "Review", "elements": [], "kind": "review"},
    ]
    tags = {"type": "array", "items": {"type": "string"}}
    schema = {"type": "object", "properties": {**_COND_SCHEMA["properties"], "tags": tags}}
    values = {"kind": "b", "detail": "kept", "tags": []}
    assert _review(schema, values, None, pages)[-1] == _mrkdwn("*kind*: b")


def test_only_a_form_with_a_review_page_has_a_review():
    assert review_page(_question(_REVIEWED)) is None
    question = _question(_REVIEWED, None, None, _REVIEW_PAGES[:1])
    assert review_page(question) is None
    with pytest.raises(ValueError, match="no review page"):
        review_view(question, _opened(question))


def test_review_readback_shows_a_placeholder_when_nothing_is_entered():
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    pages = [
        {"title": "Fill", "elements": [{"kind": "field", "name": "name"}]},
        {"title": "Review", "elements": [], "kind": "review"},
    ]
    blocks = _review(schema, {}, None, pages)
    assert blocks[-1]["text"]["text"] == "No answers to review yet."


def test_review_readback_empty_line_reads_the_caller_review_empty():
    form = {"review_empty": "Nothing filled in yet."}
    assert _review(_REVIEWED, None, None, _REVIEW_PAGES, form=form)[-1] == _mrkdwn("Nothing filled in yet.")


def test_slotted_display_block_is_empty_until_a_value_fills_it():
    schema = {"type": "object", "properties": {"x": {"type": "string"}}}
    pages = [{"title": "P", "elements": [{"kind": "body", "slot": "total"}, {"kind": "field", "name": "x"}]}]
    # No value for the slot yet -> the block renders nothing (it fills on a reaction).
    assert [b["type"] for b in _blocks(schema, {}, None, pages)] == ["header", "input"]
    # A filled slot renders the body section (a computed total shows here).
    filled = _blocks(schema, {}, None, pages, display={"total": "Total: 42"})
    assert filled[1] == _mrkdwn("Total: 42")


def test_a_null_slot_value_shows_the_block_own_text_or_nothing():
    # ``null`` leaves the slot unfilled, the same as a slot no reaction has filled yet.
    schema = {"type": "object", "properties": {"x": {"type": "string"}}}
    pages = [
        {
            "title": "P",
            "elements": [
                {"kind": "heading", "slot": "title", "text": "Your entry"},
                {"kind": "body", "slot": "total"},
                {"kind": "field", "name": "x"},
            ],
        }
    ]
    blocks = _blocks(schema, {}, None, pages, display={"title": None, "total": None})
    assert [b["type"] for b in blocks] == ["header", "header", "input"]
    assert blocks[1] == {"type": "header", "text": {"type": "plain_text", "text": "Your entry"}}


def test_a_zero_slot_value_is_drawn():
    schema = {"type": "object", "properties": {"x": {"type": "string"}}}
    pages = [{"title": "P", "elements": [{"kind": "body", "slot": "total"}, {"kind": "field", "name": "x"}]}]
    blocks = _blocks(schema, {}, None, pages, display={"total": 0})
    assert blocks[1] == _mrkdwn("0")


@pytest.mark.parametrize(
    ("value", "text"),
    [(True, "true"), (False, "false"), (10, "10"), (10.0, "10"), (10.5, "10.5")],
    ids=["true", "false", "int", "whole-float", "float"],
)
def test_a_scalar_slot_value_reads_as_the_widget_writes_it(value: Any, text: str):
    # A boolean or number in a text slot reads as JSON writes it, the text the widget and the
    # hosted page show for the same value.
    schema = {"type": "object", "properties": {"x": {"type": "string"}}}
    pages = [{"title": "P", "elements": [{"kind": "body", "slot": "total"}, {"kind": "field", "name": "x"}]}]
    blocks = _blocks(schema, {}, None, pages, display={"total": value})
    assert blocks[1] == _mrkdwn(text)


def test_slotted_image_with_no_source_degrades_to_its_alt_text():
    schema = {"type": "object", "properties": {"x": {"type": "string"}}}
    pages = [
        {
            "title": "P",
            "elements": [{"kind": "image", "slot": "chart", "alt": "a chart"}, {"kind": "field", "name": "x"}],
        }
    ]
    blocks = _blocks(schema, {}, None, pages)
    assert blocks[1] == _mrkdwn("a chart")


_SERVED_PICTURE = "/api/interactions/media/" + "S" * 43
_UNLOADABLE_PICTURE = (
    r"^form picture cannot be drawn on slack \(display slot 'chart'\): its source is not an absolute http\(s\) url "
    r"slack can load$"
)


@pytest.mark.parametrize(
    "src", [_SERVED_PICTURE, "data:image/png;base64,iVBORw0KGgo=", "c3RhdGlj", "https://@/x.png", "http://:80/x.png"]
)
def test_a_static_picture_slack_cannot_load_is_refused(src: str):
    schema = {"type": "object", "properties": {"x": {"type": "string"}}}
    pages = [
        {"title": "P", "elements": [{"kind": "image", "src": src, "alt": "a chart"}, {"kind": "field", "name": "x"}]}
    ]
    with pytest.raises(
        FormSchemaError,
        match=r"^form picture cannot be drawn on slack \(static picture\): its source is not an absolute "
        r"http\(s\) url slack can load$",
    ):
        _blocks(schema, {}, None, pages)


@pytest.mark.parametrize("value", [_SERVED_PICTURE, "https://@/x.png", "http://:80/x.png"])
def test_a_slotted_picture_value_slack_cannot_load_is_refused(value: str):
    schema = {"type": "object", "properties": {"x": {"type": "string"}}}
    pages = [
        {
            "title": "P",
            "elements": [{"kind": "image", "slot": "chart", "alt": "a chart"}, {"kind": "field", "name": "x"}],
        }
    ]
    with pytest.raises(FormSchemaError, match=_UNLOADABLE_PICTURE):
        _blocks(schema, {}, None, pages, display={"chart": value})


def test_a_slotted_picture_link_is_drawn():
    schema = {"type": "object", "properties": {"x": {"type": "string"}}}
    pages = [
        {
            "title": "P",
            "elements": [{"kind": "image", "slot": "chart", "alt": "a chart"}, {"kind": "field", "name": "x"}],
        }
    ]
    blocks = _blocks(schema, {}, None, pages, display={"chart": "https://x/c.png"})
    assert blocks[1] == {"type": "image", "image_url": "https://x/c.png", "alt_text": "a chart"}


# -- B: conditional show/hide, evaluated here (platform logic) -------------------------------


_COND_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["a", "b"]},
        "detail": {"type": "string", "visibleWhen": {"field": "kind", "equals": "a"}},
    },
}


def test_a_form_opens_without_the_fields_its_conditions_hide():
    by_id = _by_field(_blocks(_COND_SCHEMA))
    assert list(by_id) == ["kind"]
    assert by_id["kind"]["dispatch_action"] is True


def test_a_prefilled_field_appears_with_its_value_once_shown():
    question = _question(_COND_SCHEMA, {"detail": "as asked"})
    shown = fields_view(question, replace(_opened(question), values={"kind": "a", "detail": "as asked"}))
    assert _by_field(shown["blocks"])["detail"]["element"]["initial_value"] == "as asked"


def test_a_hidden_fields_prefill_slack_cannot_show_is_refused():
    schema = {
        "type": "object",
        "properties": {
            "kind": {"type": "string"},
            "on": {"type": "string", "format": "date", "visibleWhen": {"field": "kind", "equals": "a"}},
        },
    }
    with pytest.raises(FormSchemaError, match="'on' date value"):
        _blocks(schema, {"on": "soon"})


def test_shown_fields_come_in_the_order_they_are_drawn():
    pages = [
        {"title": "One", "elements": [{"kind": "field", "name": "b"}, {"kind": "body", "text": "x"}]},
        {"title": "Two", "elements": [{"kind": "field", "name": "a"}, {"kind": "field", "name": "c"}]},
        {"title": "Review", "elements": [], "kind": "review"},
    ]
    hidden = {"type": "string", "visibleWhen": {"field": "a", "equals": "yes"}}
    schema = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}, "c": hidden}}
    question = _question(schema, None, None, pages)
    assert shown_fields(question, {}) == ["b", "a"]
    assert shown_fields(question, {"a": "yes"}) == ["b", "a", "c"]


def test_conditional_field_hidden_when_its_predicate_is_false():
    by_id = _by_field(_blocks(_COND_SCHEMA, {"kind": "b"}))
    assert "detail" not in by_id
    assert "kind" in by_id


def test_conditional_field_shown_when_its_predicate_is_true():
    by_id = _by_field(_blocks(_COND_SCHEMA, {"kind": "a"}))
    assert "detail" in by_id


# -- A: reacting form controls + the reaction update applied --------------------------------


_REACTIONS: dict[str, Any] = {"field_changed": ["qty"], "page_advanced": [], "submitted": False, "choices": []}


def test_reaction_field_carries_dispatch_action_and_config():
    schema = {"type": "object", "properties": {"qty": {"type": "integer"}}}
    (block,) = _blocks(schema, {}, None, None, reactions=_REACTIONS)
    assert block["dispatch_action"] is True
    assert block["element"]["dispatch_action_config"] == {"trigger_actions_on": ["on_enter_pressed"]}


def test_a_line_is_drawn_under_its_field_or_over_the_form():
    schema = {"type": "object", "properties": {"qty": {"type": "integer"}, "note": {"type": "string"}}}
    question = _question(schema)
    lines = (
        ViewLine(field="qty", text="at most <9>", about="qty", painted=None),
        ViewLine(field=None, text="Could not update", about="note", painted=1),
    )
    drawn = fields_view(question, replace(_opened(question), lines=lines))["blocks"]
    assert [b.get("block_id") or b["text"]["text"] for b in drawn] == [
        "Q",
        "Could not update",
        "qty/0",
        ":warning: at most &lt;9&gt;",
        "note/0",
    ]


def test_a_line_of_a_hidden_field_is_not_drawn():
    question = _question(_COND_SCHEMA, {"kind": "b"})
    line = ViewLine(field="detail", text="too long", about="detail", painted=1)
    assert len(fields_view(question, replace(_opened(question), lines=(line,)))["blocks"]) == 2


def test_private_metadata_holds_the_id_and_the_callers_unavailable_line_alone():
    question = _question(_COND_SCHEMA, {"kind": "a"}, None, None, wording={"status": {"unavailable": "Closed now."}})
    view = replace(_opened(question), display={"total": "42"}, time_zone="Asia/Jerusalem")
    assert json.loads(fields_view(question, view)["private_metadata"]) == {"id": "int-42", "unavailable": "Closed now."}


def test_private_metadata_is_measured_in_characters_against_slacks_cap():
    room = 3000 - len('{"id":"int-42","unavailable":""}')
    view = _view(_COND_SCHEMA, wording={"status": {"unavailable": "ש" * room}})
    assert len(view["private_metadata"]) == 3000
    with pytest.raises(FormSchemaError, match="private_metadata exceeds 3000"):
        _view(_COND_SCHEMA, wording={"status": {"unavailable": "ש" * (room + 1)}})


def test_a_hebrew_list_fits_as_its_english_twin_does():
    schema = {"type": "object", "properties": {"plan": {"type": "string"}}}
    hebrew = [{"value": str(n), "label": f"אפשרות ארוכה מאוד מספר {n}"} for n in range(25)]
    drawn = _blocks(schema, None, {"plan": hebrew})
    assert [option["text"]["text"] for option in drawn[0]["element"]["options"]] == [o["label"] for o in hebrew]


# -- a value the form sets is drawn under a new block id -------------------------------------


@pytest.mark.parametrize("name", ["qty", "a/b", "a/7", "/"])
def test_a_block_id_reads_as_its_field_and_its_write_count(name: str):
    assert split_block_id(field_block_id(name, 12)) == (name, 12)


def test_a_field_is_drawn_under_the_count_of_its_writes():
    schema = {"type": "object", "properties": {"a/b": {"type": "string"}, "c": {"type": "string"}}}
    question = _question(schema)
    view = replace(_opened(question), counts={"a/b": 2, "c": 0}, values={"a/b": "set"})
    drawn = fields_view(question, view)["blocks"][1:]
    assert [(b["block_id"], b["element"].get("initial_value")) for b in drawn] == [("a/b/2", "set"), ("c/0", None)]


def test_an_entry_made_under_an_older_count_is_dropped():
    schema = {"type": "object", "properties": {"a/b": {"type": "string"}, "c": {"type": "string"}}}
    question = _question(schema)
    view = replace(_opened(question), counts={"a/b": 2, "c": 1})
    state = {
        "a/b/1": {FIELD_ACTION_ID: {"type": "plain_text_input", "value": "old"}},
        "c/1": {FIELD_ACTION_ID: {"type": "plain_text_input", "value": "new"}},
    }
    assert taken_entries(question, view, state) == {"c": "new"}


# -- the views that end a form ---------------------------------------------------------------


def _line_of(view: dict[str, Any]) -> str:
    (section,) = view["blocks"]
    assert "submit" not in view
    return section["text"]["text"]


def test_the_waiting_and_sent_views_hold_one_line_and_submit_nothing():
    form = {"title": "Your details", "cancel": "Leave"}
    question = _question(_COND_SCHEMA, wording={"form": form})
    for view, line in [
        (waiting_view(question), "Sending your answer…"),
        (sent_view(question), "Your answer was sent."),
    ]:
        assert _line_of(view) == line
        assert (view["title"]["text"], view["close"]["text"]) == ("Your details", "Leave")


def test_the_waiting_view_takes_the_callers_words():
    assert _line_of(waiting_view(_question(_COND_SCHEMA, wording={"status": {"sending": "שולחים…"}}))) == "שולחים…"


@pytest.mark.parametrize(
    ("status", "line"),
    [({"unavailable": "Closed <now>."}, "Closed &lt;now&gt;."), ({}, "This question is no longer available.")],
)
def test_the_unavailable_view_is_read_from_the_view_the_payload_carries(status: dict[str, str], line: str):
    form = {"title": "Your details", "cancel": "Leave"}
    payload_view = _view(_COND_SCHEMA, wording={"form": form, "status": status})
    view = unavailable_view(payload_view)
    assert _line_of(view) == line
    assert (view["title"], view["close"]) == (payload_view["title"], payload_view["close"])


# -- loud caps and edge branches on the new surfaces -----------------------------------------


def test_array_items_enum_must_be_a_non_empty_list():
    schema = {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string", "enum": []}}}}
    with pytest.raises(FormSchemaError, match=r"tags.*non-empty list"):
        _blocks(schema)


def test_empty_per_send_option_list_is_refused_naming_the_field():
    schema = {"type": "object", "properties": {"tier": {"type": "string"}}}
    with pytest.raises(FormSchemaError, match=r"tier.*non-empty"):
        _blocks(schema, {}, {"tier": []})


def test_over_long_page_title_is_a_loud_cap_error():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    pages = [{"title": "t" * 151, "elements": [{"kind": "field", "name": "a"}]}]
    with pytest.raises(FormSchemaError, match="page title"):
        _blocks(schema, {}, {}, pages)


def test_conditional_in_operator_hides_and_shows():
    schema = {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["a", "b", "c"]},
            "detail": {"type": "string", "visibleWhen": {"field": "kind", "in": ["a", "c"]}},
        },
    }
    assert "detail" in _by_field(_blocks(schema, {"kind": "c"}))
    assert "detail" not in _by_field(_blocks(schema, {"kind": "b"}))


def test_non_object_property_with_values_still_raises():
    # With values given, the visibility pass walks the properties first (skipping the non-dict
    # one) before the field build refuses it — never a silent skip.
    schema = {"type": "object", "properties": {"bad": "nope"}}
    with pytest.raises(FormSchemaError, match="must be an object"):
        _blocks(schema, {"x": 1})


def test_review_readback_renders_a_boolean_as_yes_no():
    schema = {"type": "object", "properties": {"ok": {"type": "boolean", "title": "OK"}}}
    pages = [
        {"title": "Fill", "elements": [{"kind": "field", "name": "ok"}]},
        {"title": "Review", "elements": [], "kind": "review"},
    ]
    blocks = _review(schema, {"ok": True}, None, pages)
    assert blocks[-1]["text"]["text"] == "*OK*: Yes"


def test_review_readback_renders_a_boolean_in_the_caller_words():
    schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean", "title": "OK"}, "late": {"type": "boolean", "title": "Late"}},
    }
    pages = [
        {"title": "Fill", "elements": [{"kind": "field", "name": "ok"}, {"kind": "field", "name": "late"}]},
        {"title": "Review", "elements": [], "kind": "review"},
    ]
    words = {"fields": {"ok": {"true_label": "Agreed"}, "late": {"false_label": "On time"}}}
    blocks = _review(schema, {"ok": True, "late": False}, None, pages, form=words)
    assert blocks[-1]["text"]["text"] == "*OK*: Agreed\n*Late*: On time"


def test_boolean_radio_draws_the_caller_true_and_false_labels():
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    (block,) = _blocks(schema, field_wording={"ok": {"true_label": "Agreed", "false_label": "Declined"}})
    assert block["element"]["type"] == "radio_buttons"
    assert [(o["text"]["text"], o["value"]) for o in block["element"]["options"]] == [
        ("Agreed", "true"),
        ("Declined", "false"),
    ]


def test_boolean_radio_fills_an_unset_side_with_the_default_word():
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    (block,) = _blocks(schema, field_wording={"ok": {"false_label": "Declined"}})
    assert [o["text"]["text"] for o in block["element"]["options"]] == ["Yes", "Declined"]


@pytest.mark.parametrize("member", ["true_label", "false_label"])
def test_boolean_radio_label_over_75_is_a_loud_cap_error(member):
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    with pytest.raises(FormSchemaError, match=rf"'ok'.*{member}.*75"):
        _blocks(schema, field_wording={"ok": {member: "x" * 76}})
    (block,) = _blocks(schema, field_wording={"ok": {member: "x" * 75}})
    assert "x" * 75 in [o["text"]["text"] for o in block["element"]["options"]]


def test_a_long_review_readback_is_drawn_whole():
    note = "word " * 1200
    drawn = _review(_REVIEWED, {"note": note}, None, _REVIEW_PAGES)[2:]
    assert len(drawn) == 3
    assert " ".join(section["text"]["text"] for section in drawn) == f"*note*: {note}"


def _page_with(element: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"title": "P", "elements": [element, {"kind": "field", "name": "a"}]}]


def test_an_over_long_display_heading_is_refused_and_a_long_body_drawn_whole():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    with pytest.raises(FormSchemaError, match="display heading exceeds"):
        _blocks(schema, None, None, _page_with({"kind": "heading", "text": "h" * 151}))
    drawn = _blocks(schema, None, None, _page_with({"kind": "body", "text": "b" * 3001}))
    assert [b["type"] for b in drawn] == ["header", "section", "section", "input"]


def test_a_text_slack_cannot_split_is_refused():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    with pytest.raises(FormSchemaError, match="one link in it is over 3000"):
        _blocks(schema, None, None, _page_with({"kind": "body", "text": "https://x.y/" + "b" * 3000}))


def test_image_display_with_no_source_and_no_alt_renders_nothing():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    pages = [{"title": "P", "elements": [{"kind": "image", "slot": "pic"}, {"kind": "field", "name": "a"}]}]
    # No static src, no slot value, no alt -> nothing to draw, so the block is skipped.
    assert [b["type"] for b in _blocks(schema, {}, None, pages)] == ["header", "input"]


def test_validate_form_schema_refuses_an_over_cap_modal():
    props = {f"f{i}": {"type": "string"} for i in range(100)}
    with pytest.raises(FormSchemaError, match="modal exceeds 100 blocks"):
        validate_form_schema({"type": "object", "properties": props}, "q", ())


@pytest.mark.parametrize(
    "entry",
    [
        {"type": "multi_static_select", "selected_options": "not-a-list"},
        {"type": "plain_text_input", "value": 123},
        {"type": "checkboxes"},
        {"type": "datepicker", "selected_date": "2026-01-01"},
    ],
)
def test_array_value_tolerates_odd_entries(entry):
    schema = {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}}}}
    state = {"tags": {FIELD_ACTION_ID: entry}}
    # An unreadable/odd array entry yields no list, never a guess.
    assert _taken(schema, state) == {"tags": None}


def test_option_description_renders_as_the_second_line_on_a_radio_group():
    schema = {"type": "object", "properties": {"plan": {"type": "string"}}}
    options = {"plan": [{"value": "s", "label": "Standard", "description": "2-3 days"}]}
    (block,) = _blocks(schema, {}, options)

    element = block["element"]
    # A short per-send list is a radio group; the option carries its second line verbatim.
    assert element["type"] == "radio_buttons"
    assert element["options"] == [
        {
            "text": {"type": "plain_text", "text": "Standard"},
            "value": "s",
            "description": {"type": "plain_text", "text": "2-3 days"},
        }
    ]


def test_option_description_renders_on_a_static_select_above_the_threshold():
    schema = {"type": "object", "properties": {"plan": {"type": "string"}}}
    options = {
        "plan": [
            {"value": f"p{i}", "label": f"Plan {i}", "description": f"desc {i}"}
            for i in range(RADIO_OPTION_THRESHOLD + 1)
        ]
    }
    (block,) = _blocks(schema, {}, options)

    element = block["element"]
    assert element["type"] == "static_select"
    assert element["options"][0]["description"] == {"type": "plain_text", "text": "desc 0"}


def test_option_description_renders_on_a_checkboxes_group():
    schema = {"type": "object", "properties": {"plans": {"type": "array", "items": {"type": "string"}}}}
    options = {"plans": [{"value": "a", "label": "Alpha", "description": "first"}]}
    (block,) = _blocks(schema, {}, options)

    element = block["element"]
    assert element["type"] == "checkboxes"
    assert element["options"][0]["description"] == {"type": "plain_text", "text": "first"}


def test_option_description_renders_on_a_multi_static_select_above_the_threshold():
    schema = {"type": "object", "properties": {"plans": {"type": "array", "items": {"type": "string"}}}}
    options = {
        "plans": [
            {"value": f"a{i}", "label": f"Alpha {i}", "description": f"d{i}"} for i in range(RADIO_OPTION_THRESHOLD + 1)
        ]
    }
    (block,) = _blocks(schema, {}, options)

    element = block["element"]
    assert element["type"] == "multi_static_select"
    assert element["options"][0]["description"] == {"type": "plain_text", "text": "d0"}


def test_option_without_a_description_carries_no_description_key():
    schema = {"type": "object", "properties": {"plan": {"type": "string"}}}
    (block,) = _blocks(schema, {}, {"plan": [{"value": "s", "label": "Standard"}]})
    assert "description" not in block["element"]["options"][0]


def test_over_long_option_description_is_a_loud_cap_error():
    schema = {"type": "object", "properties": {"plan": {"type": "string"}}}
    options = {"plan": [{"value": "s", "label": "Standard", "description": "d" * 76}]}
    with pytest.raises(FormSchemaError, match="description exceeds 75 characters"):
        _blocks(schema, {}, options)


def test_field_description_renders_as_the_input_block_hint():
    schema = {"type": "object", "properties": {"amount": {"type": "string", "description": "in whole units"}}}
    (block,) = _blocks(schema)
    assert block["hint"] == {"type": "plain_text", "text": "in whole units"}


def test_blank_field_description_draws_no_hint():
    schema = {"type": "object", "properties": {"amount": {"type": "string", "description": "   "}}}
    (block,) = _blocks(schema)
    assert "hint" not in block


def test_over_long_field_description_is_a_loud_cap_error():
    schema = {"type": "object", "properties": {"amount": {"type": "string", "description": "d" * 2001}}}
    with pytest.raises(FormSchemaError, match="hint exceeds"):
        _blocks(schema)


def test_validate_form_schema_refuses_an_over_cap_field_description():
    schema = {"type": "object", "properties": {"amount": {"type": "string", "description": "d" * 2001}}}
    with pytest.raises(FormSchemaError, match="hint exceeds"):
        validate_form_schema(schema, "q", ())


def test_number_bounds_render_as_the_number_inputs_min_and_max():
    schema = {
        "type": "object",
        "properties": {
            "qty": {"type": "integer", "minimum": 1, "maximum": 9},
            "rate": {"type": "number", "minimum": 0.5},
            "free": {"type": "number", "exclusiveMinimum": 0},
        },
    }
    by_id = {name: block["element"] for name, block in _by_field(_blocks(schema)).items()}
    assert by_id["qty"] == {
        "type": "number_input",
        "action_id": FIELD_ACTION_ID,
        "is_decimal_allowed": False,
        "min_value": "1",
        "max_value": "9",
    }
    assert by_id["rate"]["min_value"] == "0.5"
    assert "max_value" not in by_id["rate"]
    # An exclusive bound has no Slack element: the answer door refuses it, pinned under the field.
    assert "min_value" not in by_id["free"]


def test_an_integer_fields_bounds_are_the_tightest_whole_numbers():
    # An integer input admits no decimal, so its bounds are whole numbers: a fractional bound
    # rounds inward (the same whole numbers pass) and an integral float reads without ``.0``.
    schema = {
        "type": "object",
        "properties": {
            "qty": {"type": "integer", "minimum": 1.5, "maximum": 9.5},
            "whole": {"type": "integer", "minimum": 1.0, "maximum": 3.0},
            "low": {"type": "integer", "minimum": -2.5},
        },
    }
    by_id = {name: block["element"] for name, block in _by_field(_blocks(schema)).items()}
    assert (by_id["qty"]["min_value"], by_id["qty"]["max_value"]) == ("2", "9")
    assert (by_id["whole"]["min_value"], by_id["whole"]["max_value"]) == ("1", "3")
    assert by_id["low"]["min_value"] == "-2"


def test_a_number_fields_bounds_read_as_plain_decimals():
    schema = {"type": "object", "properties": {"rate": {"type": "number", "minimum": 1.0, "maximum": 1e20}}}
    element = _blocks(schema)[0]["element"]
    assert (element["min_value"], element["max_value"]) == ("1", "100000000000000000000")


def test_email_format_renders_an_email_text_input():
    schema = {"type": "object", "properties": {"contact": {"type": "string", "format": "email"}}}
    assert _blocks(schema)[0]["element"] == {"type": "email_text_input", "action_id": FIELD_ACTION_ID}


# -- a range with a time on each end: each time draws and reads back right after its date ---------

# The times are declared LAST in the schema.
_TIMED_RANGE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "start": {"type": "string", "format": "date", "title": "Start"},
        "end": {"type": "string", "format": "date", "rangeStart": "start", "title": "End"},
        "note": {"type": "string", "title": "Note"},
        "start_time": {"type": "string", "format": "time", "title": "Start time", "timeOf": "start"},
        "end_time": {"type": "string", "format": "time", "title": "End time", "timeOf": "end"},
    },
}


def _drawn(blocks: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [
        (split_block_id(block["block_id"])[0], block["element"]["type"]) for block in blocks if block["type"] == "input"
    ]


_TIMED_DRAWN = [
    ("start", "datepicker"),
    ("start_time", "timepicker"),
    ("end", "datepicker"),
    ("end_time", "timepicker"),
]


def test_a_page_less_form_draws_each_timepicker_right_after_its_datepicker():
    assert _drawn(_blocks(_TIMED_RANGE)) == [*_TIMED_DRAWN, ("note", "plain_text_input")]


def test_a_page_draws_each_timepicker_right_after_its_datepicker():
    pages = [
        {
            "title": "When",
            "elements": [
                {"kind": "field", "name": "start"},
                {"kind": "field", "name": "end"},
                {"kind": "field", "name": "start_time"},
                {"kind": "field", "name": "end_time"},
            ],
        }
    ]
    assert _drawn(_blocks(_TIMED_RANGE, {}, None, pages)) == _TIMED_DRAWN


def test_a_display_element_between_a_date_and_its_time_draws_after_the_time():
    pages = [
        {
            "title": "When",
            "elements": [
                {"kind": "field", "name": "start"},
                {"kind": "body", "text": "Then"},
                {"kind": "field", "name": "start_time"},
            ],
        }
    ]
    blocks = _blocks(_TIMED_RANGE, {}, None, pages)
    assert [(b["type"], b.get("block_id") or b["text"]["text"]) for b in blocks[1:]] == [
        ("input", "start/0"),
        ("input", "start_time/0"),
        ("section", "Then"),
    ]


def test_a_review_readback_lists_each_time_right_after_its_date():
    pages = [
        {
            "title": "When",
            "elements": [
                {"kind": "field", "name": "start"},
                {"kind": "field", "name": "end"},
                {"kind": "field", "name": "start_time"},
                {"kind": "field", "name": "end_time"},
                {"kind": "field", "name": "note"},
            ],
        },
        {"title": "Review", "elements": [], "kind": "review"},
    ]
    values = {"start": "2026-05-01", "end": "2026-05-02", "note": "hi", "start_time": "09:00", "end_time": "10:00"}
    blocks = _review(_TIMED_RANGE, values, None, pages)
    assert blocks[-1]["text"]["text"].split("\n") == [
        "*Start*: 2026-05-01",
        "*Start time*: 09:00",
        "*End*: 2026-05-02",
        "*End time*: 10:00",
        "*Note*: hi",
    ]


@pytest.mark.parametrize("sent", [False, True])
def test_a_review_readback_names_each_choice(sent: bool):
    named = {
        "one": [{"value": "a", "label": "First"}, {"value": "b", "label": "Second"}],
        "many": [{"value": "x", "label": "Red"}, {"value": "y", "label": "Blue"}],
    }
    listed = {
        name: {} if sent else {"oneOf": [{"const": c["value"], "title": c["label"]} for c in choices]}
        for name, choices in named.items()
    }
    schema = {
        "type": "object",
        "properties": {
            "one": {"type": "string", "title": "One", **listed["one"]},
            "many": {"type": "array", "title": "Many", "items": {"type": "string", **listed["many"]}},
        },
    }
    pages = [
        {"title": "Fill", "elements": [{"kind": "field", "name": name} for name in named]},
        {"title": "Review", "elements": [], "kind": "review"},
    ]
    blocks = _review(schema, {"one": "b", "many": ["x", "y"]}, named if sent else None, pages)
    assert blocks[-1]["text"]["text"] == "*One*: Second\n*Many*: Red, Blue"


@pytest.mark.parametrize(
    ("zone", "clock"), [("America/Los_Angeles", "2026-12-31 17:00 PST"), (None, "2027-01-01 01:00 UTC")]
)
def test_a_review_readback_shows_a_moment_in_the_readers_own_zone(zone: str | None, clock: str):
    schema = {
        "type": "object",
        "properties": {
            "at": {"type": "string", "format": "date-time", "title": "At"},
            "on": {"type": "string", "format": "date", "title": "On"},
        },
    }
    pages = [
        {"title": "Fill", "elements": [{"kind": "field", "name": name} for name in ("at", "on")]},
        {"title": "Review", "elements": [], "kind": "review"},
    ]
    values = {"at": "2027-01-01T01:00:00+00:00", "on": "2026-12-31"}
    blocks = _review(schema, values, None, pages, time_zone=zone)
    assert blocks[-1]["text"]["text"] == (f"*At*: <!date^1798765200^{{date_short}} {{time}}|{clock}>\n*On*: 2026-12-31")
