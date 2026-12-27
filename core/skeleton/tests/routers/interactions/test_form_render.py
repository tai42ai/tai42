"""Interactions callback GET door: server-side rendering of a channel-delivered form
question's schema into an escaped HTML form."""

from __future__ import annotations

import html
import json
import re

import pytest

from tai42_skeleton.routers import interactions as router
from tai42_skeleton.routers.interactions.form_render import _reactions_attr

from ._harness import _seed_form, _seed_form_payload, _seed_reacting_form, make_request


async def test_get_form_ticket_renders_schema_form(wired):
    schema = {
        "type": "object",
        "required": ["name"],
        "properties": {
            "name": {"type": "string", "title": "Full <name> & id"},
            "color": {"type": "string", "enum": ["red", "blue"]},
            "size": {"type": "string", "enum": ["xs", "s", "m", "l", "xl", "xxl"]},
            "agree": {"type": "boolean"},
            "count": {"type": "integer"},
        },
    }
    await _seed_form(wired, schema=schema)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    # The label is HTML-escaped — the raw angle brackets/ampersand never inject markup.
    assert "Full &lt;name&gt; &amp; id" in body
    assert "<name>" not in body
    # Each control is present and typed for the submit script; ``required`` rides
    # the required field only.
    assert 'data-field="name" data-kind="string" type="text" required' in body
    # A SHORT enum (<= the radio threshold) renders a radio group, one input per choice.
    assert 'type="radio" name="color" data-field="color" data-kind="string" value="red"' in body
    assert 'type="radio" name="color" data-field="color" data-kind="string" value="blue"' in body
    # A LONG enum (above the threshold) renders a dropdown instead.
    assert '<select data-field="size" data-kind="string"' in body
    assert '<option value="xl">xl</option>' in body
    assert 'data-field="agree" data-kind="boolean" type="checkbox"' in body
    assert 'data-field="count" data-kind="number" type="number"' in body
    # The form-page CSP widens only to a constant inline script + same-origin fetch.
    csp = resp.headers["content-security-policy"]
    assert "script-src 'unsafe-inline'" in csp
    assert "connect-src 'self'" in csp
    assert resp.headers["cache-control"] == "no-store"


async def test_get_form_ticket_renders_prefill_and_per_send_options(wired):
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "color": {"type": "string", "enum": ["red", "blue"]},
            "count": {"type": "integer"},
            "agree": {"type": "boolean"},
        },
    }
    data = {
        "values": {"name": "Al", "color": "green", "count": 3, "agree": True},
        "options": {"color": [{"value": "green", "label": "Green"}, {"value": "amber", "label": "Amber"}]},
    }
    await _seed_form_payload(wired, format_payload={"schema": schema, "data": data})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    # Prefilled text/number values ride the control's ``value`` attribute.
    assert 'data-field="name" data-kind="string" type="text" value="Al"' in body
    assert 'data-field="count" data-kind="number" type="number" step="1" value="3"' in body
    # A prefilled checkbox is checked.
    assert (
        'data-field="agree" data-kind="boolean" type="checkbox" data-true-label="Yes" data-false-label="No" checked'
        in body
    )
    # Per-send options REPLACE the schema enum: two choices render a radio group, labels
    # shown and values posted, the prefilled choice pre-checked.
    assert 'data-field="color" data-kind="string" value="green" checked> Green' in body
    assert 'data-field="color" data-kind="string" value="amber"> Amber' in body
    # The replaced enum values never render.
    assert ">red<" not in body
    assert ">blue<" not in body


async def test_get_form_ticket_renders_field_and_option_second_lines(wired):
    # A field's schema ``description`` draws as a <small class="hint"> second line; a per-send
    # option's ``description`` draws as a <small class="choice-desc"> under a radio/checkbox
    # label and folds onto the label of a <select> row (which has no second-line slot). A blank
    # description is absent.
    schema = {
        "type": "object",
        "properties": {
            "note": {"type": "string", "title": "Your note", "description": "Keep it short"},
            "blank": {"type": "string", "title": "Blank", "description": "   "},
            "tier": {"type": "string", "enum": ["a", "b"]},
            "many": {"type": "string", "enum": ["a", "b", "c", "d", "e", "f"]},
            "extras": {"type": "array", "items": {"type": "string"}},
        },
    }
    data = {
        "options": {
            "tier": [
                {"value": "a", "label": "Standard", "description": "2 hours, 50"},
                {"value": "b", "label": "Express", "description": "1 hour, 90"},
            ],
            "many": [
                {"value": "a", "label": "A", "description": "first"},
                {"value": "b", "label": "B"},
                {"value": "c", "label": "C"},
                {"value": "d", "label": "D"},
                {"value": "e", "label": "E"},
                {"value": "f", "label": "F"},
            ],
            "extras": [{"value": "x", "label": "Extra", "description": "adds 10"}],
        }
    }
    await _seed_form_payload(wired, format_payload={"schema": schema, "data": data})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    # A field's description is a hint between the label and the control.
    assert '<small class="hint">Keep it short</small>' in body
    # A blank description draws no hint.
    assert "Blank<br><small" not in body
    # A radio option (<= threshold) carries its description as a <small> second line.
    assert '> Standard<small class="choice-desc">2 hours, 50</small></label>' in body
    assert '> Express<small class="choice-desc">1 hour, 90</small></label>' in body
    # A long enum renders a <select>; the description folds onto the option text (no second-line slot).
    assert ">A — first</option>" in body
    assert ">B</option>" in body
    # A checkbox (array) option carries its description as a <small> second line.
    assert '> Extra<small class="choice-desc">adds 10</small></label>' in body


async def test_get_form_ticket_renders_second_lines_on_chips_textarea_and_date_range(wired):
    # A chip carries its option's description as a <small> second line inside the pill; a chips
    # group and a text area draw the field's description as a hint under the label; a date-range
    # pair draws each end's description under that end's own label.
    schema = {
        "type": "object",
        "properties": {
            "colour": {"type": "string", "enum": ["r", "b"], "control": "chips", "description": "Tap one"},
            "notes": {"type": "string", "control": "textarea", "description": "A few lines"},
            "start": {"type": "string", "format": "date", "title": "From", "description": "First day"},
            "end": {"type": "string", "format": "date", "rangeStart": "start", "title": "To"},
        },
    }
    data = {"options": {"colour": [{"value": "r", "label": "Red", "description": "warm"}, {"value": "b"}]}}
    await _seed_form_payload(wired, format_payload={"schema": schema, "data": data})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    assert '<fieldset class="chips"><legend>colour</legend><small class="hint">Tap one</small>' in body
    assert '> Red<small class="choice-desc">warm</small></label>' in body
    assert 'value="b"> b</label>' in body
    assert '<label>notes<br><small class="hint">A few lines</small><textarea' in body
    assert '<label>From<br><small class="hint">First day</small><input data-field="start"' in body
    assert '<label>To<br><input data-field="end"' in body


async def test_get_form_ticket_renders_format_controls(wired):
    schema = {
        "type": "object",
        "properties": {
            "day": {"type": "string", "format": "date"},
            "at": {"type": "string", "format": "time"},
            "stamp": {"type": "string", "format": "date-time"},
        },
    }
    data = {"values": {"day": "2024-01-15"}}
    await _seed_form_payload(wired, format_payload={"schema": schema, "data": data})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    # ``format: date`` renders the native date control with the prefilled ISO value.
    assert 'data-field="day" data-kind="string" type="date" value="2024-01-15"' in body
    assert 'data-field="at" data-kind="string" type="time"' in body
    assert 'data-field="stamp" data-kind="datetime" type="datetime-local"' in body


async def test_get_form_ticket_renders_input_mode_controls(wired):
    schema = {
        "type": "object",
        "properties": {
            "plain": {"type": "string", "inputMode": "text"},
            "num": {"type": "string", "inputMode": "numeric"},
            "dec": {"type": "string", "inputMode": "decimal"},
            "phone": {"type": "string", "inputMode": "tel"},
            "mail": {"type": "string", "inputMode": "email"},
            "link": {"type": "string", "inputMode": "url"},
        },
    }
    data = {"values": {"mail": "a@b.com"}}
    await _seed_form_payload(wired, format_payload={"schema": schema, "data": data})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    # Each kind picks its keyboard and checks nothing: a native type that checks or rewrites the
    # value (number, email, url) is never drawn, so each stays ``type="text"`` with an
    # ``inputmode`` hint. ``data-kind="string"`` is kept for every kind so the submit script posts
    # the string.
    assert 'data-field="plain" data-kind="string" type="text"' in body
    assert 'data-field="num" data-kind="string" type="text" inputmode="numeric"' in body
    assert 'data-field="dec" data-kind="string" type="text" inputmode="decimal"' in body
    assert 'data-field="phone" data-kind="string" type="tel"' in body
    assert 'data-field="mail" data-kind="string" type="text" inputmode="email"' in body
    assert 'data-field="link" data-kind="string" type="text" inputmode="url"' in body
    # Prefill rides the value attribute whatever the keyboard.
    assert 'data-field="mail" data-kind="string" type="text" inputmode="email" value="a@b.com"' in body


async def test_get_form_ticket_renders_pages_as_steps(wired):
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "count": {"type": "integer"}},
    }
    pages = [
        {"title": "Who", "elements": [{"kind": "field", "name": "name"}]},
        {"title": "How many", "elements": [{"kind": "field", "name": "count"}]},
    ]
    await _seed_form_payload(wired, format_payload={"schema": schema, "pages": pages})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    # One step section per page; the first is visible, the rest hidden until Next. Each
    # section carries its raw page title so the submit script can match a page_advanced
    # reaction trigger against it.
    assert '<section class="step" dir="auto" data-step="0" data-page-title="Who">' in body
    assert '<section class="step" dir="auto" data-step="1" data-page-title="How many" hidden>' in body
    # Each step's heading is focusable (``tabindex="-1"``) so the script can move focus
    # to it when a step becomes visible; the script's ``show(i)`` targets ``h2`` as its
    # fallback focus target after the step's first control.
    assert '<h2 tabindex="-1">Who</h2>' in body
    assert '<h2 tabindex="-1">How many</h2>' in body
    assert "steps[i].querySelector('h2')" in body
    assert "focusTarget.focus()" in body
    # Back/Next/Submit nav is present for the step script to wire.
    assert 'data-nav="back"' in body
    assert 'data-nav="next"' in body
    assert 'data-nav="submit"' in body


async def test_get_form_ticket_renders_multi_select(wired):
    schema = {
        "type": "object",
        "properties": {"tags": {"type": "array", "items": {"type": "string", "enum": ["red", "blue", "green"]}}},
    }
    await _seed_form_payload(wired, format_payload={"schema": schema})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    # Array-of-strings renders a checkbox group — each box contributes to the submitted list.
    assert 'type="checkbox" data-field="tags" data-kind="array" value="red"' in body
    assert 'type="checkbox" data-field="tags" data-kind="array" value="green"' in body


async def test_get_form_ticket_renders_date_bounds(wired):
    schema = {
        "type": "object",
        "properties": {
            "d": {
                "type": "string",
                "format": "date",
                "minDate": "2024-01-01",
                "maxDate": "2024-12-31",
                "unavailableDates": ["sunday"],
            },
        },
    }
    await _seed_form_payload(wired, format_payload={"schema": schema})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    assert 'type="date" min="2024-01-01" max="2024-12-31"' in body
    assert "data-unavailable=" in body


async def test_get_form_ticket_groups_a_drawable_date_range(wired):
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date", "title": "From"},
            "end": {
                "type": "string",
                "format": "date",
                "rangeStart": "start",
                "minDays": 1,
                "maxDays": 14,
                "title": "To",
            },
        },
    }
    await _seed_form_payload(wired, format_payload={"schema": schema})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    # A drawable pair (same page, both format date, same visibleWhen, no sibling depends on an
    # end) is ONE fieldset grouping the two date inputs, labelled by both ends' titles.
    assert '<fieldset class="daterange"><legend>From \u2013 To</legend>' in body
    assert 'data-field="start" data-kind="string" type="date"' in body
    assert 'data-field="end" data-kind="string" type="date"' in body
    # The pair is one field row (the END's own row is not drawn separately).
    assert 'data-field-row="start"' in body
    assert 'data-field-row="end"' not in body
    # The answer is still the two date strings — nothing is recombined.
    assert body.count('type="date"') == 2


async def test_get_form_ticket_draws_a_date_range_as_two_fields_when_a_sibling_depends_on_an_end(wired):
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date", "title": "From"},
            "end": {"type": "string", "format": "date", "rangeStart": "start", "title": "To"},
            # A sibling whose visibleWhen names the END dissolves the merge: the pair stays two
            # date fields so the sibling's conditional still references a real control.
            "note": {"type": "string", "visibleWhen": {"field": "end", "equals": "2024-01-01"}},
        },
    }
    await _seed_form_payload(wired, format_payload={"schema": schema})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    assert '<fieldset class="daterange">' not in body
    assert 'data-field-row="start"' in body
    assert 'data-field-row="end"' in body
    assert 'data-field="start" data-kind="string" type="date"' in body
    assert 'data-field="end" data-kind="string" type="date"' in body


async def test_get_form_ticket_renders_chips_for_a_string_enum(wired):
    schema = {
        "type": "object",
        "properties": {"colour": {"type": "string", "enum": ["red", "blue"], "control": "chips"}},
    }
    await _seed_form_payload(wired, format_payload={"schema": schema})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    # A chip grid is a radio group inside a pill-styled fieldset; each pill keeps the radio
    # markup the submit script reads (name/data-field/data-kind="string").
    assert '<fieldset class="chips">' in body
    assert '<label class="choice chip"><input type="radio" name="colour" data-field="colour" ' in body
    assert 'data-kind="string" value="red"' in body
    # The page CSS hides the radio and styles the label as a pill.
    assert "fieldset.chips label.chip:has(:checked)" in body


async def test_get_form_ticket_renders_chips_for_an_array_of_strings(wired):
    schema = {
        "type": "object",
        "required": ["tags"],
        "properties": {
            "tags": {
                "type": "array",
                "items": {"type": "string", "enum": ["a", "b", "c"]},
                "control": "chips",
            }
        },
    }
    await _seed_form_payload(wired, format_payload={"schema": schema})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    # Several chips selected -> checkboxes, data-kind="array"; the required group still carries
    # the data-array-required marker the submit script checks.
    assert '<fieldset class="chips" data-array-required="1">' in body
    assert '<label class="choice chip"><input type="checkbox" data-field="tags" data-kind="array" value="a"' in body


async def test_get_form_ticket_renders_a_dropdown_for_a_short_string_enum(wired):
    schema = {
        "type": "object",
        "required": ["colour"],
        "properties": {
            "colour": {"type": "string", "enum": ["red", "blue"], "control": "dropdown"},
            "size": {"type": "string", "enum": ["s", "m"]},
        },
    }
    await _seed_form_payload(wired, format_payload={"schema": schema})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    # The blank first row leaves a required dropdown empty until a real choice is made.
    assert (
        '<select data-field="colour" data-kind="string" dir="auto" required><option value="">—</option>'
        '<option value="red">red</option><option value="blue">blue</option></select>'
    ) in body
    assert '<input type="radio" name="colour"' not in body
    # A list of the same length that names no control keeps its round buttons.
    assert '<input type="radio" name="size"' in body


async def test_get_form_ticket_renders_round_buttons_for_a_long_radio_list(wired):
    codes = [f"c{n}" for n in range(7)]
    schema = {
        "type": "object",
        "properties": {
            "declared": {"type": "string", "enum": codes, "control": "radio"},
            "sent": {"type": "string", "control": "radio"},
        },
    }
    options = {"sent": [{"value": code, "label": code.upper()} for code in codes]}
    await _seed_form_payload(wired, format_payload={"schema": schema, "data": {"values": {}, "options": options}})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    assert body.count('<input type="radio" name="declared"') == 7
    assert body.count('<input type="radio" name="sent"') == 7
    assert "<select" not in body


async def test_get_form_ticket_shows_the_names_of_named_choices(wired):
    named = [{"const": "IL", "title": "Israel"}, {"const": "FR", "title": "France", "description": "Mainland"}]
    schema = {
        "type": "object",
        "properties": {
            "short": {"type": "string", "oneOf": named},
            "menu": {"type": "string", "oneOf": named, "control": "dropdown"},
            "many": {"type": "array", "items": {"type": "string", "oneOf": named}},
        },
    }
    data = {"values": {"menu": "FR"}, "options": {}}
    await _seed_form_payload(wired, format_payload={"schema": schema, "data": data})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    assert '<input type="radio" name="short" data-field="short" data-kind="string" value="IL"' in body
    assert '<option value="IL">Israel</option>' in body
    assert "France — Mainland</option>" in body
    assert '<input type="checkbox" data-field="many" data-kind="array" value="FR"' in body
    assert body.count("Israel") >= 3


async def test_get_form_ticket_draws_a_dropdown_array_as_its_checkbox_group(wired):
    # HTML has no dropdown that takes several choices.
    prop = {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}, "control": "dropdown"}
    await _seed_form_payload(wired, format_payload={"schema": {"type": "object", "properties": {"tags": prop}}})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    assert '<input type="checkbox" data-field="tags" data-kind="array" value="a"' in body
    assert '<select data-field="tags"' not in body


async def test_get_form_ticket_renders_a_textarea_with_its_maximum(wired):
    schema = {
        "type": "object",
        "properties": {
            "notes": {"type": "string", "control": "textarea", "maxLength": 500, "minLength": 10},
        },
    }
    await _seed_form_payload(wired, format_payload={"schema": schema})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    # A multi-line control with its native length bounds and the maximum shown as a hint.
    assert (
        '<textarea data-field="notes" data-kind="string" rows="4" dir="auto" maxlength="500" minlength="10" '
        'data-msg-min_length="Enter at least 10 characters" data-msg-max_length="Enter at most 500 characters">'
    ) in body
    assert '<small class="hint">up to 500 characters</small>' in body


async def test_get_form_ticket_draws_the_length_bounds_on_a_single_line_input(wired):
    schema = {
        "type": "object",
        "properties": {
            "code": {"type": "string", "maxLength": 12, "minLength": 3},
        },
    }
    await _seed_form_payload(wired, format_payload={"schema": schema})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    # The length bound is drawn on the plain single-line input too, with the maximum shown.
    assert '<input data-field="code" data-kind="string" type="text" maxlength="12" minlength="3"' in body
    assert '<small class="hint">up to 12 characters</small>' in body


async def test_get_form_ticket_draws_the_page_button_label_and_chrome(wired):
    schema = {"type": "object", "properties": {"name": {"type": "string"}, "count": {"type": "integer"}}}
    pages = [
        {"title": "Who", "elements": [{"kind": "field", "name": "name"}], "button_label": "Continue"},
        {"title": "How many", "elements": [{"kind": "field", "name": "count"}], "button_label": "Send request"},
    ]
    payload = {
        "schema": schema,
        "pages": pages,
        "wording": {"form": {"title": "Your <details>", "back": "Go back"}},
    }
    await _seed_form_payload(wired, format_payload=payload)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    # Each step carries its primary-button label for the submit script to draw.
    assert '<section class="step" dir="auto" data-step="0" data-page-title="Who" data-button-label="Continue">' in body
    assert 'data-button-label="Send request"' in body
    assert "back.textContent = back.hidden ? '' : backLabel;" in body
    assert "next.textContent = last ? '' : bl || 'Next';" in body
    assert "submit.textContent = last ? bl || 'Submit' : '';" in body
    # The form title heads the page (escaped), and the Back button reads the caller's word.
    assert "<title>Your &lt;details&gt;</title>" in body
    assert '<h1 dir="auto">Your &lt;details&gt;</h1>' in body
    assert '<button type="button" data-nav="back" hidden>Go back</button>' in body


async def test_get_form_ticket_chrome_defaults_when_absent(wired):
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    await _seed_form_payload(wired, format_payload={"schema": schema})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    # No wording.form -> the surface's own words.
    assert "<title>Respond</title>" in body
    assert '<h1 dir="auto">Respond</h1>' in body
    # The page's own word takes no part in the direction of the row, which the form's words decide.
    assert '<button type="button" data-nav="back" hidden dir="ltr">Back</button>' in body


async def test_get_form_ticket_draws_the_page_less_submit_label(wired):
    # A page-less form's terminal button reads wording.form.submit on the single step.
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    payload = {"schema": schema, "wording": {"form": {"submit": "Send it"}}}
    await _seed_form_payload(wired, format_payload=payload)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    assert '<section class="step" dir="auto" data-step="0" data-button-label="Send it">' in body


async def test_get_form_ticket_draws_the_caller_choice_label_on_a_select(wired):
    # A select field's empty-state prompt reads wording.form.fields[name].choice_label, escaped;
    # radio groups (short enums) draw none, and an absent label keeps the dash.
    schema = {
        "type": "object",
        "properties": {
            "size": {"type": "string", "enum": ["xs", "s", "m", "l", "xl", "xxl"]},
            "color": {"type": "string", "enum": ["red", "blue"]},
        },
    }
    payload = {"schema": schema, "wording": {"form": {"fields": {"size": {"choice_label": "Pick a <size>"}}}}}
    await _seed_form_payload(wired, format_payload=payload)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    # The select's leading blank option carries the caller's label, HTML-escaped.
    assert '<option value="">Pick a &lt;size&gt;</option>' in body
    assert "Pick a <size>" not in body
    # The radio-rendered field (and any unlabelled select) is untouched — no placeholder leaks to it.
    assert 'type="radio" name="color"' in body


async def test_get_form_ticket_select_without_a_choice_label_keeps_the_dash(wired):
    schema = {"type": "object", "properties": {"size": {"type": "string", "enum": ["xs", "s", "m", "l", "xl", "xxl"]}}}
    await _seed_form_payload(wired, format_payload={"schema": schema})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    assert '<option value="">—</option>' in body


async def test_get_form_ticket_draws_the_wording_text_attributes(wired):
    # The caller's form-page sentences, refusal sentence and submitted copy ride escaped data-*
    # attributes the constant script reads; each is written only when set.
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    payload = {
        "schema": schema,
        "wording": {
            "answer": {"rejected": "No vale ({reason}).", "rejected_final": "Cerrada <{reason}>"},
            "form": {"step_progress": "Paso {step} de {steps}", "review_empty": "Nada <todavía>"},
            "answer_page": {
                "done": {"heading": "Listo", "text": "Ya respondida"},
                "form": {"failed": "Fallo al enviar.", "choose_one": "Elige una."},
                "submitted": {"heading": "Enviado", "text": "Gracias"},
            },
        },
    }
    await _seed_form_payload(wired, format_payload=payload)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    assert 'data-text-rejected="No vale ({reason})."' in body
    assert 'data-text-failed="Fallo al enviar."' in body
    assert 'data-text-choose_one="Elige una."' in body
    assert 'data-submitted-heading="Enviado"' in body
    assert 'data-submitted-text="Gracias"' in body
    assert 'data-text-closed="Cerrada &lt;{reason}&gt;"' in body
    assert 'data-text-step_progress="Paso {step} de {steps}"' in body
    assert 'data-text-review_empty="Nada &lt;todavía&gt;"' in body
    assert 'data-done-heading="Listo"' in body
    assert 'data-done-text="Ya respondida"' in body
    # Unset members draw no attribute.
    assert "data-text-network_error" not in body
    assert "data-text-date_unavailable" not in body


def test_the_form_page_says_already_answered_in_the_done_page_s_sentence():
    from tai42_skeleton.routers.interactions.form_script import FORM_SUBMIT_SCRIPT
    from tai42_skeleton.routers.interactions.pages import _render_done_page

    sentence = re.findall('<p dir="auto">(.*)</p>', _render_done_page(None))[0]
    assert f"showEnd('done', {json.dumps(sentence)});" in FORM_SUBMIT_SCRIPT


def test_unset_sentences_draw_no_attribute():
    markup = _markup(_page({"name": {"type": "string"}}))
    assert "data-text-" not in markup
    assert "data-submitted-" not in markup
    assert "data-done-" not in markup


async def test_get_form_ticket_renders_display_blocks_among_the_fields_and_review(wired):
    schema = {"type": "object", "properties": {"name": {"type": "string"}, "age": {"type": "integer"}}}
    pages = [
        {
            "title": "Who",
            "elements": [
                {"kind": "heading", "text": "Your details"},
                {"kind": "field", "name": "name"},
                {"kind": "body", "text": "Tell us who you are."},
                {"kind": "field", "name": "age"},
                {"kind": "image", "src": "https://cdn.example/x.png", "alt": "a logo"},
            ],
        },
        {"title": "Review", "kind": "review", "elements": [{"kind": "body", "text": "Confirm?"}]},
    ]
    await _seed_form_payload(wired, format_payload={"schema": schema, "pages": pages})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    drawn = [
        "<h3>Your details</h3>",
        'data-field="name"',
        '<p class="display-body">Tell us who you are.</p>',
        'data-field="age"',
        '<img src="https://cdn.example/x.png" alt="a logo">',
        '<p class="display-body">Confirm?</p>',
        '<dl data-readback dir="auto"></dl>',
    ]
    positions = [body.index(marker) for marker in drawn]
    # Every element draws at its declared place; the review step's display precedes its readback.
    assert positions == sorted(positions)
    # The page policy admits the image sources a display block draws from: a remote https
    # url and the deployment's own same-origin served-media reference.
    directives = [directive.strip() for directive in resp.headers["content-security-policy"].split(";")]
    assert "img-src 'self' https:" in directives
    # The readback is driven from the labels embedded on the form.
    assert "data-labels=" in body


async def test_get_form_ticket_marks_slotted_images_so_the_script_draws_a_reaction_picture(wired):
    # A slotted image carries its kind on whichever element draws it, so the script turns a
    # reaction's value into a picture (or back into the alt text) whatever the element is.
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    pages = [
        {
            "title": "Who",
            "elements": [
                {"kind": "image", "slot": "chart", "src": "https://cdn.example/1.png", "alt": "Chart"},
                {"kind": "image", "slot": "badge", "alt": "Badge"},
                {"kind": "body", "slot": "total"},
                {"kind": "field", "name": "name"},
            ],
        },
    ]
    await _seed_form_payload(wired, format_payload={"schema": schema, "pages": pages})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    assert '<img data-slot="chart" data-slot-kind="image" src="https://cdn.example/1.png" alt="Chart">' in body
    assert '<p data-slot="badge" data-slot-kind="image" class="display-alt">Badge</p>' in body
    assert '<p data-slot="total" class="display-body"></p>' in body
    assert "function drawImageSlot(el, value)" in body
    assert "slots[i].getAttribute('data-slot-kind') === 'image'" in body


async def test_get_form_ticket_keeps_a_slotted_text_block_own_text_for_a_null_value(wired):
    # A null display value leaves a text slot unfilled: the block shows its own text again,
    # or nothing when it has none. The element carries that text so the script can restore it.
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    pages = [
        {
            "title": "Who",
            "elements": [
                {"kind": "heading", "slot": "title", "text": "Your <entry>"},
                {"kind": "body", "slot": "total"},
                {"kind": "field", "name": "name"},
            ],
        },
    ]
    await _seed_form_payload(wired, format_payload={"schema": schema, "pages": pages})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    assert '<h3 data-slot="title" data-slot-text="Your &lt;entry&gt;">Your &lt;entry&gt;</h3>' in body
    assert '<p data-slot="total" class="display-body"></p>' in body
    assert "slots[i].textContent = v === null ? (slots[i].getAttribute('data-slot-text') || '') : String(v);" in body


async def test_get_form_ticket_renders_conditional_field(wired):
    schema = {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["a", "b"]},
            "detail": {"type": "string", "visibleWhen": {"field": "mode", "equals": "a"}},
        },
    }
    await _seed_form_payload(wired, format_payload={"schema": schema})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    # The conditional field's row carries its predicate for the client show/hide.
    assert 'data-field-row="detail" data-visible-when=' in body
    assert "mode" in body


async def test_get_form_ticket_renders_a_reacting_form_with_the_reaction_round_trip(wired):
    # A reacting form carries its triggers on the form (data-reactions), and the submit
    # script posts the on-change round-trip to the /react sibling of THIS callback URL and
    # applies the returned update.
    schema = {
        "type": "object",
        "properties": {"colour": {"type": "string", "enum": ["r", "g"]}, "size": {"type": "string", "enum": ["s"]}},
    }
    reactions = {"field_changed": ["colour"], "page_advanced": [], "submitted": True, "choices": ["size"]}
    await _seed_reacting_form(wired, schema=schema, reactions=reactions)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    assert resp.status_code == 200
    body = bytes(resp.body).decode()
    # The triggers ride the form; the script posts the reaction to the /react sibling door.
    assert "data-reactions=" in body
    assert "&quot;field_changed&quot;: [&quot;colour&quot;]" in body
    assert "&quot;submitted&quot;: true" in body
    # ``choices`` is NOT threaded into the trigger attribute (it governs submit-time
    # membership on the server, not when the client fires a reaction).
    assert "&quot;choices&quot;" not in body
    assert "var reactUrl = window.location.pathname + '/react';" in body
    assert "toJson({ event: event, values: collect() })" in body
    assert "data.data.update" in body
    # The update is applied: values/options/errors/display all have an apply path.
    assert "function applyUpdate(update, at)" in body
    assert "rebuildChoices(n, options[n])" in body
    assert "function applyErrors(errors)" in body
    assert "function applyDisplay(display, at)" in body
    # The field_changed and submitted events are wired.
    assert "kind: 'field_changed', field: name" in body
    assert "reactions.submitted" in body


async def test_reaction_choice_rebuild_draws_option_second_lines_and_keeps_the_select_placeholder(wired):
    # A reaction that replaces a field's choices rebuilds the control client-side, drawn as the
    # server draws it: a <select> keeps its existing empty-state text (the caller's choice_label,
    # else the dash) and folds an option's second line onto the option text after " — "; a
    # radio/checkbox/chip label gets the ``choice-desc`` second line.
    schema = {"type": "object", "properties": {"colour": {"type": "string", "enum": ["r", "g"]}}}
    reactions = {"field_changed": ["colour"], "page_advanced": [], "submitted": False, "choices": []}
    await _seed_reacting_form(wired, schema=schema, reactions=reactions)
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    # The second line counts only when a non-blank string — the server's rule.
    assert "o.description.trim() !== '') ? o.description : null;" in body
    # The select keeps the placeholder it was drawn with instead of writing a fresh dash.
    assert "first.options[0].textContent : '\\u2014';" in body
    assert "blank.value = ''; blank.textContent = blankText;" in body
    assert "blank.textContent = '\\u2014';" not in body
    # A select option folds its second line onto the option text.
    assert "optionLabel(o) : optionLabel(o) + ' \\u2014 ' + second;" in body
    # A radio/checkbox/chip label carries its second line as a ``choice-desc`` small.
    assert "small.className = 'choice-desc';" in body
    assert "small.textContent = second;" in body


async def test_get_form_ticket_static_form_carries_no_reaction_wiring(wired):
    # A form with no reactions declared carries no data-reactions attribute; the reaction
    # paths in the constant script stay dormant (reactions parses to null).
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    await _seed_form_payload(wired, format_payload={"schema": schema})
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}))
    body = bytes(resp.body).decode()
    assert "data-reactions=" not in body
    # The constant script still defines the (dormant) reaction machinery.
    assert "var reactUrl = window.location.pathname + '/react';" in body


def test_reactions_attr_is_empty_for_a_non_reacting_or_triggerless_block():
    # The defensive backstop: the request model forbids a reactions block with no trigger (or
    # without a reaction_tool), but the renderer never emits a data-reactions attribute for a
    # missing, non-dict, or trigger-less block — only a real reacting form carries one.
    assert _reactions_attr(None) == ""
    assert _reactions_attr("nope") == ""
    assert _reactions_attr({"field_changed": [], "page_advanced": [], "submitted": False}) == ""


def test_reactions_attr_carries_only_the_triggers_not_choices():
    # The on-change triggers ride the attribute; choices (a submit-time server concern) does not.
    attr = _reactions_attr({"field_changed": ["a"], "page_advanced": ["P"], "submitted": True, "choices": ["a"]})
    assert "field_changed" in attr
    assert "page_advanced" in attr
    assert "submitted" in attr
    assert "choices" not in attr


# === the shapes caught on the page ===========================================


def _page(
    properties: dict,
    *,
    required: list[str] | None = None,
    data: dict | None = None,
    wording: dict | None = None,
    pages: list | None = None,
) -> str:
    from tai42_skeleton.routers.interactions.form_render import _render_form_page

    schema: dict = {"type": "object", "properties": properties}
    if required is not None:
        schema["required"] = required
    payload: dict = {"schema": schema}
    if wording is not None:
        payload["wording"] = wording
    if pages is not None:
        payload["pages"] = pages
    if data is not None:
        payload["data"] = data
    return _render_form_page(payload)


def test_a_pattern_field_carries_its_regex_and_the_platform_sentence():
    body = _page({"code": {"type": "string", "pattern": "^[0-9]{4}$"}})
    assert 'data-pattern="^[0-9]{4}$"' in body
    assert 'data-msg-pattern="This value is not in the expected form"' in body
    # The native ``pattern`` attribute (anchored, a different regex dialect) is never drawn.
    assert " pattern=" not in body


def test_an_email_field_draws_the_email_control_and_the_platform_regex():
    body = _page({"email": {"type": "string", "format": "email"}})
    assert 'data-field="email" data-kind="string" type="email"' in body
    assert 'data-format-pattern="^[^@\\s]+@[^@\\s][^@\\s.]*\\.[^@\\s]+$"' in body
    assert 'data-msg-format="Enter a valid email address"' in body


def test_time_and_date_time_fields_carry_the_platform_regex():
    body = _page({"at": {"type": "string", "format": "time"}, "stamp": {"type": "string", "format": "date-time"}})
    assert 'data-format-pattern="^[0-9]{2}:[0-9]{2}(:[0-9]{2})?$"' in body
    assert 'data-msg-format="Enter a time as HH:MM"' in body
    # The control takes a day and a clock time and has no place for a time zone.
    assert 'data-msg-format="Enter a date and a time"' in body


def test_every_element_of_a_persons_text_takes_its_direction_from_it():
    from tai42_skeleton.routers.interactions.pages import _render_awaiting_page, _render_confirm_page, _render_done_page

    body = _page({"name": {"type": "string"}, "note": {"type": "string", "control": "textarea"}})
    assert " lang=" not in body
    for opened in ("<h1", '<section class="step"', '<div class="nav"', '<div id="err" role="alert"'):
        assert f'{opened} dir="auto"' in body
    for control in ('<input data-field="name"', '<textarea data-field="note"'):
        assert re.search(rf'{control}[^>]* dir="auto"', body)
    for page in (_render_confirm_page(None), _render_done_page(None), _render_awaiting_page(None)):
        assert " lang=" not in page
        assert '<h1 dir="auto">' in page
        assert '<p dir="auto">' in page


def test_a_date_and_time_carries_its_bounds_and_its_prefilled_instant():
    prop = {
        "type": "string",
        "format": "date-time",
        "minDate": "2026-03-01",
        "maxDate": "2026-03-31",
        "unavailableDates": ["sunday"],
    }
    body = _page({"at": prop}, data={"values": {"at": "2026-03-02T09:30:00+02:00"}, "options": {}})
    assert 'min="2026-03-01T00:00" max="2026-03-31T23:59"' in body
    assert 'data-unavailable="[&quot;sunday&quot;]"' in body
    # Only the browser knows the visitor's zone, so the instant is not a drawn value.
    assert 'data-instant="2026-03-02T09:30:00+02:00"' in body
    assert 'value="2026-03-02' not in body


def test_a_time_prefilled_to_the_second_is_picked_by_the_second():
    schema = {"at": {"type": "string", "format": "time"}, "late": {"type": "string", "format": "time"}}
    body = _page(schema, data={"values": {"at": "09:30", "late": "23:59:59"}, "options": {}})
    assert 'type="time" value="09:30"' in body
    assert 'type="time" step="1" value="23:59:59"' in body


def test_a_number_field_draws_its_bounds_and_their_sentences():
    body = _page({"qty": {"type": "integer", "minimum": 1, "maximum": 9}, "rate": {"type": "number"}})
    assert 'data-field="qty" data-kind="number" type="number" step="1" min="1" max="9"' in body
    assert 'data-msg-minimum="Enter a number of at least 1"' in body
    assert 'data-msg-maximum="Enter a number of at most 9"' in body
    assert 'data-msg-type="Enter a whole number"' in body
    assert 'data-msg-type="Enter a number"' in body


def test_an_integer_fields_drawn_bounds_are_whole_numbers():
    # The browser steps an integer input from its ``min``, so a fractional minimum would refuse
    # every whole number: the drawn bounds are the tightest whole numbers within the schema's.
    body = _page({"qty": {"type": "integer", "minimum": 1.5, "maximum": 3.5}})
    assert 'data-field="qty" data-kind="number" type="number" step="1" min="2" max="3"' in body


def test_text_length_bounds_carry_their_sentences():
    body = _page({"nick": {"type": "string", "minLength": 3, "maxLength": 9}})
    assert 'data-msg-min_length="Enter at least 3 characters"' in body
    assert 'data-msg-max_length="Enter at most 9 characters"' in body


def test_a_date_field_carries_its_bound_sentences():
    body = _page({"on": {"type": "string", "format": "date", "minDate": "2026-01-01", "maxDate": "2026-12-31"}})
    assert 'data-msg-min_date="Choose a date on or after 2026-01-01"' in body
    assert 'data-msg-max_date="Choose a date on or before 2026-12-31"' in body


def test_a_range_end_carries_its_start_and_span():
    body = _page(
        {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start", "minDays": 2, "maxDays": 5},
        }
    )
    assert 'data-range-start="start" data-min-days="2" data-max-days="5"' in body
    assert 'data-msg-range_order="The end date must be on or after the start date"' in body
    assert 'data-msg-range_span="Choose between 2 and 5 days"' in body


def test_the_callers_invalid_sentence_rides_the_field():
    body = _page(
        {"email": {"type": "string", "format": "email"}},
        wording={"form": {"fields": {"email": {"invalid": "Enter your <work> address"}}}},
    )
    assert 'data-invalid="Enter your &lt;work&gt; address"' in body


def test_a_pattern_and_a_format_each_keep_their_own_regex():
    body = _page({"email": {"type": "string", "format": "email", "pattern": "@example\\.org$"}})
    assert 'data-pattern="@example\\.org$"' in body
    assert 'data-format-pattern="^[^@' in body


def test_the_callers_invalid_sentence_rides_every_choice_and_checkbox():
    # The answer door may refuse a value no control of these checks, and the sentence shown is the
    # caller's: a group carries it once, a select, a free list's text area and a checkbox themselves.
    fields = {
        "pick": {"type": "string", "enum": ["a", "b"]},
        "chip": {"type": "string", "enum": ["a", "b"], "control": "chips"},
        "big": {"type": "string", "enum": [str(n) for n in range(12)]},
        "tags": {"type": "array", "items": {"type": "string", "enum": ["x", "y"]}, "maxItems": 1},
        "pills": {"type": "array", "items": {"type": "string", "enum": ["x", "y"]}, "control": "chips"},
        "lines": {"type": "array", "items": {"type": "string"}},
        "agree": {"type": "boolean"},
    }
    words = {name: {"invalid": f"No <{name}>"} for name in fields}
    markup = _markup(_page(fields, required=["tags"], wording={"form": {"fields": words}}))
    assert '<fieldset data-invalid="No &lt;pick&gt;">' in markup
    assert '<fieldset class="chips" data-invalid="No &lt;chip&gt;">' in markup
    assert '<select data-field="big" data-kind="string" dir="auto" data-invalid="No &lt;big&gt;">' in markup
    assert '<fieldset data-array-required="1" data-invalid="No &lt;tags&gt;">' in markup
    assert '<fieldset class="chips" data-invalid="No &lt;pills&gt;">' in markup
    assert '<textarea data-field="lines" data-kind="arraytext" dir="auto" data-invalid="No &lt;lines&gt;">' in markup
    assert 'data-field="agree" data-kind="boolean" type="checkbox" ' in markup
    assert 'data-true-label="Yes" data-false-label="No" data-invalid="No &lt;agree&gt;"' in markup


def test_a_select_option_whose_second_line_is_folded_carries_its_label_alone():
    from tai42_skeleton.routers.interactions.form_render import _render_form_page

    options: list[dict] = [{"value": f"v{n}", "label": f"Label {n}"} for n in range(6)]
    options[0]["description"] = "<more>"
    markup = _markup(
        _render_form_page(
            {
                "schema": {"type": "object", "properties": {"pick": {"type": "string", "enum": ["v0"]}}},
                "data": {"options": {"pick": options}},
            }
        )
    )
    assert '<option value="v0" data-label="Label 0">Label 0 — &lt;more&gt;</option>' in markup
    assert '<option value="v1">Label 1</option>' in markup


def test_a_field_with_no_shape_carries_no_shape_attribute():
    markup = _page({"name": {"type": "string"}, "agree": {"type": "boolean"}}).split("<script>")[0]
    assert "data-pattern" not in markup
    assert "data-format-pattern" not in markup
    assert "data-msg-" not in markup
    assert "data-invalid" not in markup


def test_the_page_checks_every_shape_itself_rather_than_the_browsers_submit_validation():
    # The browser's own submit-time validation would refuse a native shape (an email, a number
    # bound) with its own bubble before the page's script runs; ``novalidate`` hands every check to
    # the script, which shows the field's sentence (and the browser's bubble for a missing value).
    assert '<form id="askform" novalidate ' in _page({"email": {"type": "string", "format": "email"}})


def test_the_page_script_catches_shapes_and_pins_the_door_refusal():
    from tai42_skeleton.routers.interactions.form_script import FORM_SUBMIT_SCRIPT

    assert "function shapeError(" in FORM_SUBMIT_SCRIPT
    assert "new RegExp(" in FORM_SUBMIT_SCRIPT
    assert "data-range-start" in FORM_SUBMIT_SCRIPT
    assert "function pinFieldError(" in FORM_SUBMIT_SCRIPT
    assert "data.field" in FORM_SUBMIT_SCRIPT


def test_the_page_script_radio_branch_skips_an_absent_value_before_comparing():
    # A reaction clears a field with ``null``; a radio option whose value is the string "null"
    # must not read as picked, so the radio branch checks for an absent value before comparing.
    from tai42_skeleton.routers.interactions.form_script import FORM_SUBMIT_SCRIPT

    assert (
        "el.checked = value !== null && value !== undefined && String(el.value) === String(value);"
        in FORM_SUBMIT_SCRIPT
    )


def test_the_door_refusal_is_pinned_once_even_when_its_field_is_on_another_step():
    # The refusal's sentence is pinned under the named field once; showing the step that holds
    # the field keeps the pinned box (``show`` clears no field error), so the field reads it once.
    from tai42_skeleton.routers.interactions.form_script import FORM_SUBMIT_SCRIPT

    assert FORM_SUBMIT_SCRIPT.count("pinFieldError(data.field, ") == 1
    show_body = FORM_SUBMIT_SCRIPT.split("function show(i) {", 1)[1].split("\n  function ", 1)[0]
    assert "clearFieldErrors" not in show_body


# === a time paired with each end of a date range ==============================


def _timed_range(**extra: dict) -> dict:
    # The two times are declared last, so the drawn order is the drawing step's, not the schema's.
    return {
        "start": {"type": "string", "format": "date", "title": "From"},
        "end": {"type": "string", "format": "date", "rangeStart": "start", "title": "To"},
        **extra,
        "start_time": {"type": "string", "format": "time", "timeOf": "start", "title": "From time"},
        "end_time": {"type": "string", "format": "time", "timeOf": "end", "title": "To time"},
    }


def _drawn_fields(body: str) -> list[str]:
    markup = body.split("<script>")[0]
    return re.findall(r'data-field="([^"]+)"', markup)


def _control(body: str, name: str) -> str:
    match = re.search(rf'<input data-field="{name}"[^>]*>', body)
    assert match is not None, name
    return match.group(0)


def test_a_timed_range_draws_four_controls_in_one_group_in_drawing_order():
    body = _page(_timed_range())
    group = body.split('<fieldset class="daterange">', 1)[1].split("</fieldset>", 1)[0]
    assert _drawn_fields(group) == ["start", "start_time", "end", "end_time"]
    assert "<legend>From \u2013 To</legend>" in group
    assert "From time" in group
    assert "To time" in group
    # Each time is drawn once, inside the group: never again as its own row.
    assert _drawn_fields(body) == ["start", "start_time", "end", "end_time"]
    assert 'data-field-row="start_time"' not in body
    assert 'data-field-row="end_time"' not in body


_END_BEFORE_START = {
    "b": {"type": "string"},
    "end": {"type": "string", "format": "date", "rangeStart": "start"},
    "end_time": {"type": "string", "format": "time", "timeOf": "end"},
    "note": {"type": "string"},
    "start": {"type": "string", "format": "date"},
    "start_time": {"type": "string", "format": "time", "timeOf": "start"},
    "a": {"type": "string"},
}


@pytest.mark.parametrize("surface", ["page-less", "one page", "a page with a display block between the ends"])
def test_a_range_whose_end_is_declared_first_draws_each_control_once(surface: str):
    pages = None
    if surface != "page-less":
        elements: list[dict] = [{"kind": "field", "name": name} for name in _END_BEFORE_START]
        if surface != "one page":
            elements.insert(3, {"kind": "heading", "text": "Between"})
        pages = [{"title": "Dates", "elements": elements}]
    body = _page(_END_BEFORE_START, pages=pages)
    group = body.split('<fieldset class="daterange">', 1)[1].split("</fieldset>", 1)[0]
    assert _drawn_fields(group) == ["start", "start_time", "end", "end_time"]
    assert _drawn_fields(body) == ["b", "note", "start", "start_time", "end", "end_time", "a"]


def test_an_unmerged_timed_range_draws_each_time_after_its_date():
    note = {"note": {"type": "string", "visibleWhen": {"field": "end", "equals": "2026-01-01"}}}
    body = _page(_timed_range(**note))
    assert '<fieldset class="daterange">' not in body
    assert _drawn_fields(body) == ["start", "start_time", "end", "end_time", "note"]
    assert 'data-field-row="end_time"' in body


def test_the_end_time_carries_its_start_time_and_the_time_order_sentence():
    body = _page(_timed_range())
    end_time = _control(body, "end_time")
    assert 'data-time-of="end"' in end_time
    assert 'data-range-start-time="start_time"' in end_time
    assert 'data-msg-range_order="The end time must be on or after the start time"' in end_time
    start_time = _control(body, "start_time")
    assert 'data-time-of="start"' in start_time
    assert "data-range-start-time" not in start_time
    assert "data-msg-range_order" not in start_time


def test_the_callers_invalid_sentence_rides_a_grouped_time():
    body = _page(_timed_range(), wording={"form": {"fields": {"end_time": {"invalid": "Finish after you begin"}}}})
    assert 'data-invalid="Finish after you begin"' in _control(body, "end_time")


def test_an_instant_pair_marks_its_end_and_a_mixed_pair_does_not():
    def end_control(start_format: str, end_format: str) -> str:
        body = _page(
            {
                "start": {"type": "string", "format": start_format},
                "end": {"type": "string", "format": end_format, "rangeStart": "start"},
            }
        )
        return _control(body, "end")

    assert "data-range-instant" in end_control("date-time", "date-time")
    assert "data-range-instant" not in end_control("date", "date-time")
    assert "data-range-instant" not in end_control("date-time", "date")
    assert "data-range-instant" not in end_control("date", "date")


def test_the_review_readback_lists_each_time_after_its_date():
    pages = [
        {
            "title": "When",
            "elements": [
                {"kind": "field", "name": "start"},
                {"kind": "field", "name": "end"},
                {"kind": "field", "name": "start_time"},
                {"kind": "field", "name": "end_time"},
            ],
        },
        {"title": "Review", "kind": "review", "elements": []},
    ]
    body = _page(_timed_range(), pages=pages)
    match = re.search(r'data-labels="([^"]*)"', body)
    assert match is not None
    raw = html.unescape(match.group(1))
    assert list(json.loads(raw)) == ["start", "start_time", "end", "end_time"]


def test_the_page_script_orders_same_day_times_and_reads_written_dates():
    from tai42_skeleton.routers.interactions.form_script import FORM_SUBMIT_SCRIPT

    assert "data-range-start-time" in FORM_SUBMIT_SCRIPT
    assert "data-range-instant" in FORM_SUBMIT_SCRIPT
    assert "iso.slice(0, 10)" in FORM_SUBMIT_SCRIPT


def test_the_page_script_pairs_a_range_only_while_its_start_row_is_shown():
    # The server drops a hidden START from the answer, so the page judges a pair (order, span,
    # same-day time) only while START's row is shown.
    shown_start = _script_function("shownStart")
    assert "row.hidden ? null : control" in shown_start
    assert "var startControl = shownStart(el);" in _script_function("shapeError")
    assert "var startDate = endDate ? shownStart(endDate) : null;" in _script_function("timeBeforeStart")


def test_the_page_script_bounds_each_range_end_picker_by_its_shown_start():
    # Each range END date input's min is the later of its own min and its shown date START's
    # value, redrawn whenever a value, a shown row or the shown step changes.
    from tai42_skeleton.routers.interactions.form_script import FORM_SUBMIT_SCRIPT

    bound = _script_function("boundRangeEnds")
    assert "var start = shownStart(el);" in bound
    assert "start.type === 'date'" in bound
    assert "day > own" in bound
    typed = FORM_SUBMIT_SCRIPT.split("form.addEventListener('input', function (ev) {", 1)[1].split("\n  });", 1)[0]
    assert "refreshFromValues();" in typed
    assert "refreshFromValues(); maybeReactField(ev.target);" in FORM_SUBMIT_SCRIPT
    assert "refreshFromValues();\n    fillReadback(steps[i]);" in FORM_SUBMIT_SCRIPT
    # Under a START-drawn min but not its own, the END reads the order sentence, not the bound one.
    assert "v.rangeUnderflow && underOwnMin(el)" in _script_function("shapeError")


# === the caller's form and field words on the callback page ==================


def test_the_could_not_update_sentence_rides_the_form_chapter():
    body = _page({"name": {"type": "string"}}, wording={"form": {"update_failed": "No se pudo actualizar: {reason}"}})
    assert 'data-text-update_failed="No se pudo actualizar: {reason}"' in body


def test_the_page_chapter_no_longer_carries_the_could_not_update_sentence():
    body = _page(
        {"name": {"type": "string"}},
        wording={"answer_page": {"form": {"update_failed": "No se pudo actualizar."}}},
    )
    assert "data-text-update_failed" not in body.split("<script>")[0]


def test_the_callers_length_hint_replaces_the_maximum_line():
    body = _page(
        {
            "code": {"type": "string", "maxLength": 12},
            "notes": {"type": "string", "control": "textarea", "maxLength": 500},
        },
        wording={
            "form": {
                "fields": {
                    "code": {"length_hint": "hasta {max} <letras>"},
                    "notes": {"length_hint": "máximo {max}"},
                }
            }
        },
    )
    assert '<small class="hint">hasta 12 &lt;letras&gt;</small>' in body
    assert '<small class="hint">máximo 500</small>' in body
    assert "characters</small>" not in body


def test_a_field_without_a_length_hint_keeps_the_maximum_line():
    body = _page({"code": {"type": "string", "maxLength": 12}}, wording={"form": {"fields": {"other": {}}}})
    assert '<small class="hint">up to 12 characters</small>' in body


def test_the_callers_yes_no_words_ride_the_boolean_control():
    body = _page(
        {"agree": {"type": "boolean"}, "plain": {"type": "boolean"}},
        wording={"form": {"fields": {"agree": {"true_label": "Sí", "false_label": "No <nunca>"}}}},
    )
    assert (
        'data-field="agree" data-kind="boolean" type="checkbox" '
        'data-true-label="Sí" data-false-label="No &lt;nunca&gt;"' in body
    )
    assert 'data-true-label="Yes" data-false-label="No"' in _control(body, "plain")


@pytest.mark.parametrize(("value", "checked"), [(None, []), (True, ["true"]), (False, ["false"])])
def test_a_boolean_under_radio_draws_its_two_words_and_starts_unpicked(value, checked):
    body = _page(
        {"agree": {"type": "boolean", "control": "radio"}, "plain": {"type": "boolean", "control": "radio"}},
        required=["agree"],
        data={"values": {} if value is None else {"agree": value}, "options": {}},
        wording={"form": {"fields": {"agree": {"true_label": "Sí", "false_label": "Nunca"}}}},
    )
    drawn = re.findall(r'<input type="radio" name="agree"[^>]*value="(\w+)"([^>]*)> (\w+)</label>', body)
    assert [(answer, word) for answer, _, word in drawn] == [("true", "Sí"), ("false", "Nunca")]
    assert [answer for answer, attrs, _ in drawn if " checked" in attrs] == checked
    assert all(" required" in attrs for _, attrs, _ in drawn)
    plain = re.findall(r'<input type="radio" name="plain"[^>]*data-kind="boolean"([^>]*)> (\w+)</label>', body)
    assert [word for _, word in plain] == ["Yes", "No"]
    assert not any(" required" in attrs for attrs, _ in plain)


def test_the_review_readback_draws_a_boolean_with_the_callers_words():
    from tai42_skeleton.routers.interactions.form_script import FORM_SUBMIT_SCRIPT

    assert "data-true-label" in FORM_SUBMIT_SCRIPT
    assert "data-false-label" in FORM_SUBMIT_SCRIPT


def test_the_callers_required_sentence_rides_every_required_control():
    sentence = "Rellena <esto>"
    escaped = "Rellena &lt;esto&gt;"
    fields = {
        "name": {"type": "string"},
        "pick": {"type": "string", "enum": ["a", "b"]},
        "big": {"type": "string", "enum": [str(n) for n in range(12)]},
        "tags": {"type": "array", "items": {"type": "string", "enum": ["x", "y"]}},
        "start": {"type": "string", "format": "date"},
        "end": {"type": "string", "format": "date", "rangeStart": "start"},
        "count": {"type": "integer"},
    }
    words = {name: {"required": sentence} for name in fields}
    body = _page(fields, required=list(fields), wording={"form": {"fields": words}}).split("<script>")[0]
    assert re.search(rf'<input data-field="name"[^>]* required data-required="{escaped}"', body)
    assert len(re.findall(rf'type="radio"[^>]* required data-required="{escaped}"', body)) == 2
    assert re.search(rf'<select data-field="big"[^>]* required data-required="{escaped}"', body)
    assert re.search(rf'<fieldset data-array-required="1" data-required="{escaped}">', body)
    assert re.search(rf'<input data-field="start"[^>]* required data-required="{escaped}"', body)
    assert re.search(rf'<input data-field="end"[^>]* required data-required="{escaped}"', body)
    assert re.search(rf'<input data-field="count"[^>]* required data-required="{escaped}"', body)


def test_a_required_control_without_the_callers_sentence_carries_no_required_words():
    body = _page({"name": {"type": "string"}}, required=["name"]).split("<script>")[0]
    assert " required" in body
    assert "data-required" not in body


def test_the_page_script_shows_the_callers_required_sentence():
    from tai42_skeleton.routers.interactions.form_script import FORM_SUBMIT_SCRIPT

    assert "getAttribute('data-required')" in FORM_SUBMIT_SCRIPT


def test_rebuilt_radios_keep_the_callers_required_sentence():
    from tai42_skeleton.routers.interactions.form_script import FORM_SUBMIT_SCRIPT

    rebuild = FORM_SUBMIT_SCRIPT.split("function rebuildChoices(name, options) {", 1)[1].split("\n  function ", 1)[0]
    radios = rebuild.split("var fieldset = first.closest('fieldset')", 1)[1]
    assert "var requiredWords = first.getAttribute('data-required');" in radios
    assert "input.setAttribute('data-required', requiredWords);" in radios


def _script_function(name: str) -> str:
    from tai42_skeleton.routers.interactions.form_script import FORM_SUBMIT_SCRIPT

    return FORM_SUBMIT_SCRIPT.split(f"function {name}(", 1)[1].split("\n  function ", 1)[0]


def test_a_reaction_update_draws_its_new_lists_before_laying_its_values():
    # A reaction that replaces a list and picks from it (options {plan: [gold, silver]}, values
    # {plan: gold}) must show gold picked: the values are laid on the controls the new list drew,
    # never on the old controls the rebuild then replaces.
    apply = _script_function("applyUpdate")
    assert apply.index("rebuildChoices(n, options[n])") < apply.index("setFieldValue(n, values[n])")


def test_a_rebuilt_select_drops_a_pick_its_new_list_does_not_offer():
    select = _script_function("rebuildChoices").split("var fieldset = first.closest('fieldset')", 1)[0]
    assert "var offered = options.some(function (o) { return String(o.value) === prev; });" in select
    assert "first.value = offered ? prev : '';" in select


def test_a_rebuilt_radio_or_checkbox_group_keeps_only_the_picks_its_new_list_offers():
    # The group is drawn from the new list alone, and a box is checked only when its offered value
    # was picked, so a pick the new list does not offer leaves nothing checked for it.
    group = _script_function("rebuildChoices").split("var fieldset = first.closest('fieldset')", 1)[1]
    assert "old[j].parentNode.removeChild(old[j]);" in group
    assert "options.forEach(function (o) {" in group
    assert "if (selected[o.value]) { input.checked = true; }" in group


def test_a_page_advance_reaction_moves_on_only_when_the_page_it_leaves_still_passes():
    # The advance runs once the reaction answers: a failed reaction (null) or one returning
    # per-field errors holds the page, and the page the folded update leaves is checked again
    # with the same check the Next button ran before the reaction.
    advanced = _script_function("advanceAfterReaction")
    assert "if (!isClean(update)) { return; }" in advanced
    assert "if (!stepValid(current)) { return; }" in advanced
    assert advanced.index("if (!stepValid(current)) { return; }") < advanced.index("current++; show(current);")
    assert "postReaction({ kind: 'page_advanced', page: title }, function (update) {" in _script_function("goNext")


def test_a_submitted_reaction_sends_the_answer_only_when_the_form_it_leaves_still_passes():
    # A clean submitted reaction can withdraw a required pick: the folded form is checked again with
    # the caller-word check every page ran, so the answer leaves only when every page still passes.
    from tai42_skeleton.routers.interactions.form_script import FORM_SUBMIT_SCRIPT

    sent = _script_function("sendAfterReaction")
    assert "if (!isClean(update)) { holdSubmit(update); return; }" in sent
    assert sent.index("if (!formValid()) { press = null; return; }") < sent.index("afterReactions(sendAnswer);")
    assert "postReaction({ kind: 'submitted' }, function (update, status) {" in FORM_SUBMIT_SCRIPT


def test_the_whole_form_check_holds_the_first_page_that_fails_with_its_sentence_shown():
    # Every page is checked in order; the first that fails becomes the shown page and its check
    # runs again there, so its field carries its sentence on screen.
    whole = _script_function("formValid")
    assert "for (var i = 0; i < steps.length; i++) {" in whole
    assert "if (stepValid(i)) { continue; }" in whole
    assert "current = i; show(i); stepValid(i);" in whole
    assert whole.index("if (stepValid(i)) { continue; }") < whole.index("current = i; show(i); stepValid(i);")


# === a page's display elements drawn among its fields =========================


def _markup(body: str) -> str:
    return body.split("<script>")[0]


def _drawn_order(body: str) -> list[str]:
    # The page's controls and display blocks, in markup order: a field by name, a block by its text.
    markup = _markup(body)
    found = [(m.start(), m.group(1)) for m in re.finditer(r'<input data-field="([^"]+)"', markup)]
    found += [(m.start(), m.group(1)) for m in re.finditer(r'<p class="display-body">([^<]*)</p>', markup)]
    return [name for _start, name in sorted(found)]


def test_a_display_element_between_two_fields_draws_between_them():
    body = _page(
        {"left": {"type": "string"}, "right": {"type": "string"}},
        pages=[
            {
                "title": "Numbers",
                "elements": [
                    {"kind": "field", "name": "left"},
                    {"kind": "body", "text": "Between"},
                    {"kind": "field", "name": "right"},
                ],
            }
        ],
    )
    assert _drawn_order(body) == ["left", "Between", "right"]


def test_leading_and_trailing_display_elements_lead_and_trail():
    body = _page(
        {"left": {"type": "string"}},
        pages=[
            {
                "title": "One",
                "elements": [
                    {"kind": "body", "text": "First"},
                    {"kind": "field", "name": "left"},
                    {"kind": "body", "text": "Last"},
                ],
            }
        ],
    )
    assert _drawn_order(body) == ["First", "left", "Last"]


def test_a_display_element_between_a_date_and_its_time_draws_after_the_time():
    # A conditional field keeps the range unmerged, so each time draws as its own row after its date.
    note = {"note": {"type": "string", "visibleWhen": {"field": "end", "equals": "2026-01-01"}}}
    names = ["start", "start_time", "end", "end_time", "note"]
    elements = [{"kind": "field", "name": name} for name in names]
    elements.insert(1, {"kind": "body", "text": "Between"})
    body = _page(_timed_range(**note), pages=[{"title": "When", "elements": elements}])
    assert _drawn_order(body) == ["start", "start_time", "Between", "end", "end_time", "note"]


def test_a_display_element_between_a_drawn_range_start_and_end_draws_after_the_range():
    body = _page(
        {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start"},
        },
        pages=[
            {
                "title": "When",
                "elements": [
                    {"kind": "field", "name": "start"},
                    {"kind": "body", "text": "Between"},
                    {"kind": "field", "name": "end"},
                ],
            }
        ],
    )
    markup = _markup(body)
    assert markup.index("</fieldset>") < markup.index("Between")
    assert _drawn_order(body) == ["start", "end", "Between"]


def test_a_review_page_draws_its_display_elements_then_the_readback():
    body = _page(
        {"left": {"type": "string"}},
        pages=[
            {"title": "One", "elements": [{"kind": "field", "name": "left"}]},
            {
                "title": "Check",
                "kind": "review",
                "elements": [{"kind": "heading", "text": "Look"}, {"kind": "body", "text": "Confirm?"}],
            },
        ],
    )
    review = _markup(body).split('data-page-title="Check"', 1)[1]
    assert review.index("<h3>Look</h3>") < review.index("Confirm?") < review.index('<dl data-readback dir="auto"></dl>')
