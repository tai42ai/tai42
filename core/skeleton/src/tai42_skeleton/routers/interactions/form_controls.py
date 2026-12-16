"""One form field's HTML control on the channel form page, escaped.

Every field kind the channel subset admits draws here: scalars, a choice as a radio group (short
lists) or a select (long lists), a multiple-choice array as a checkbox group, a choice drawn as a
chip grid (``control: chips``), a multi-line text control (``control: textarea``) with its length
bound shown and enforced, a date with its native min/max bounds, and a ``rangeStart`` pair drawn as
ONE ``<fieldset>`` grouping its two date inputs, labelled by the START's and END's titles. Where a
control cannot draw a thing it DEGRADES by a documented rule, never silently: arbitrary unavailable
days cannot be disabled on a native date input, so the client best-effort-validates them at submit
and the server enforces them regardless. Each field's words (``wording.form.fields[<name>]``) ride
its control: the ``required`` sentence the script shows for a missing required value (else the
browser's own prompt), the ``length_hint`` ceiling line of a text control (else "up to {max}
characters") and the ``true_label`` / ``false_label`` the review readback draws for a boolean (else
``true`` / ``false``).
"""

from __future__ import annotations

import html
import json
from collections.abc import Mapping
from typing import Any, assert_never

from tai42_contract.interactions.models import FormControl, FormInputMode
from tai42_kit.interactions.form_vocabulary import RADIO_OPTION_THRESHOLD

from .form_shape_attrs import attr_value, field_word, field_words, number_bounds, required_attr, shape_attrs


def _text_input_attrs(prop: dict[str, Any]) -> str:
    """The HTML ``type``/``inputmode`` attributes for a plain string field, from its ``inputMode``.

    ``numeric``/``decimal`` keep ``type="text"`` with an ``inputmode`` hint so the value stays the
    typed string (a native ``type="number"`` would strip a leading zero); the rest pick the native
    input type. ``data-kind="string"`` is kept by the caller for every kind, so the submit script
    posts the typed string whatever the keyboard. Absent means a plain ``type="text"``. The schema
    is pre-validated by ``channel_form_fields``, so the value is one of the known kinds; the match
    is exhaustive, so a kind added later is a type error here until it is drawn.
    """
    if prop.get("format") == "email":
        return 'type="email"'
    mode = prop.get("inputMode")
    if mode is None:
        return 'type="text"'
    match FormInputMode(mode):
        case FormInputMode.TEXT:
            return 'type="text"'
        case FormInputMode.NUMERIC:
            return 'type="text" inputmode="numeric"'
        case FormInputMode.DECIMAL:
            return 'type="text" inputmode="decimal"'
        case FormInputMode.TEL:
            return 'type="tel"'
        case FormInputMode.EMAIL:
            return 'type="email"'
        case FormInputMode.URL:
            return 'type="url"'
        case _ as unreachable:
            assert_never(unreachable)


class FormRenderError(Exception):
    """Raised when a stored form question's schema cannot be rendered into a page.

    The schema is outside the channel-deliverable subset (``form_schema``). ``ask``
    refuses such a schema before persisting, so a form record that reaches the GET
    door MUST render; failing to is a server bug (a record that bypassed
    ``ask``), so it surfaces as a loud 500 with a logged reason, never a blank
    or half-rendered page silently dropping fields.
    """


def _second_line(text: Any) -> str | None:
    # A non-blank secondary line (a field's or an option's ``description``), else None. A
    # blank/whitespace-only value counts as absent — the same rule a blank ``title`` gets.
    return text if isinstance(text, str) and text.strip() else None


def _string_choices(
    prop: dict[str, Any], options: list[dict[str, Any]] | None
) -> list[tuple[str, str, str | None]] | None:
    # The ``(value, label, description)`` choice triples for a string property: the per-send option
    # list when given (it replaces the enum for this send), else the property's own ``enum``, else
    # None (a free-text string). A schema ``enum`` carries no labels or second lines.
    if options is not None:
        return [
            (str(option["value"]), str(option.get("label") or option["value"]), _second_line(option.get("description")))
            for option in options
        ]
    enum = prop.get("enum")
    if enum is not None:
        return [(str(choice), str(choice), None) for choice in enum]
    return None


def _array_choices(
    prop: dict[str, Any], options: list[dict[str, Any]] | None
) -> list[tuple[str, str, str | None]] | None:
    # The choice triples for an array-of-strings property: the per-send option list, else the
    # string ``items`` enum, else None (a free list the human types one entry per line).
    if options is not None:
        return [
            (str(option["value"]), str(option.get("label") or option["value"]), _second_line(option.get("description")))
            for option in options
        ]
    items = prop.get("items")
    enum = items.get("enum") if isinstance(items, dict) else None
    if isinstance(enum, list):
        return [(str(choice), str(choice), None) for choice in enum]
    return None


def _option_text(label: str, description: str | None) -> str:
    # A single-line option caption for a control that has no second-line slot (a ``<select>``
    # row): the second line is folded onto the label after an em dash so its content is never
    # dropped. A control that CAN draw a second line (radio/checkbox/chip) uses ``description`` directly.
    if description is None:
        return html.escape(label)
    return f"{html.escape(label)} — {html.escape(description)}"


def _string_select(
    esc_name: str,
    req_attr: str,
    choices: list[tuple[str, str, str | None]],
    value: Any,
    placeholder: str | None = None,
) -> str:
    # A ``<select>`` over ``(value, label, description)`` triples: a leading blank option lets an
    # optional select stay empty and forces a required one to a real choice on submit. Its label
    # is the caller's ``wording.form.fields[name].choice_label`` when set, else a dash. A native
    # ``<option>`` has no second-line slot, so a description folds onto the option text.
    blank_label = html.escape(placeholder) if placeholder else "—"
    parts = [f'<option value="">{blank_label}</option>']
    for opt_value, opt_label, opt_desc in choices:
        selected = " selected" if value is not None and str(value) == opt_value else ""
        parts.append(f'<option value="{attr_value(opt_value)}"{selected}>{_option_text(opt_label, opt_desc)}</option>')
    return f'<select data-field="{esc_name}" data-kind="string"{req_attr}>' + "".join(parts) + "</select>"


def _choicesecond_line(description: str | None) -> str:
    # The ``<small>`` second line under a radio/checkbox/chip option label, or empty when absent.
    return f'<small class="choice-desc">{html.escape(description)}</small>' if description is not None else ""


def _string_radio(esc_name: str, req_attr: str, choices: list[tuple[str, str, str | None]], value: Any) -> str:
    # A radio group over ``(value, label, description)`` triples — the short-list control.
    # ``required`` on every radio makes the browser demand one selection in the group; a
    # description renders as a ``<small>`` second line under the option label.
    parts = []
    for opt_value, opt_label, opt_desc in choices:
        checked = " checked" if value is not None and str(value) == opt_value else ""
        parts.append(
            f'<label class="choice"><input type="radio" name="{esc_name}" data-field="{esc_name}" '
            f'data-kind="string" value="{attr_value(opt_value)}"{checked}{req_attr}> {html.escape(opt_label)}'
            f"{_choicesecond_line(opt_desc)}</label>"
        )
    return "".join(parts)


def _checkbox_group(esc_name: str, choices: list[tuple[str, str, str | None]], value: Any) -> str:
    # A checkbox group for an array-of-strings (multiple-choice) field: each checked box
    # contributes its value to the submitted list; a description renders as a ``<small>`` second
    # line under the option label.
    selected = {str(item) for item in value} if isinstance(value, list) else set()
    parts = []
    for opt_value, opt_label, opt_desc in choices:
        checked = " checked" if opt_value in selected else ""
        parts.append(
            f'<label class="choice"><input type="checkbox" data-field="{esc_name}" data-kind="array" '
            f'value="{attr_value(opt_value)}"{checked}> {html.escape(opt_label)}{_choicesecond_line(opt_desc)}</label>'
        )
    return "".join(parts)


def _chip_group(
    esc_name: str, req_attr: str, choices: list[tuple[str, str, str | None]], value: Any, *, multi: bool
) -> str:
    # A choice drawn as a chip grid: tap-to-select pills over ``(value, label, description)``
    # triples. Each pill is a ``label.choice.chip`` whose input is hidden by the page CSS and tinted
    # when checked; a description renders as a ``<small>`` second line inside the pill. A
    # string chooses ONE (radios, ``data-kind="string"``), an array of strings several (checkboxes,
    # ``data-kind="array"``). The ``choice`` class and the ``data-field``/``data-kind`` markup match
    # the radio/checkbox group, so the submit script and its ``rebuildChoices`` read a chip field
    # exactly as they read the default control.
    input_type = "checkbox" if multi else "radio"
    kind = "array" if multi else "string"
    name_attr = "" if multi else f' name="{esc_name}"'
    selected = {str(item) for item in value} if multi and isinstance(value, list) else set()
    parts = []
    for opt_value, opt_label, opt_desc in choices:
        if multi:
            checked = " checked" if opt_value in selected else ""
            req = ""
        else:
            checked = " checked" if value is not None and str(value) == opt_value else ""
            req = req_attr
        parts.append(
            f'<label class="choice chip"><input type="{input_type}"{name_attr} data-field="{esc_name}" '
            f'data-kind="{kind}" value="{attr_value(opt_value)}"{checked}{req}> {html.escape(opt_label)}'
            f"{_choicesecond_line(opt_desc)}</label>"
        )
    return "".join(parts)


def _length_bounds(prop: dict[str, Any], length_hint: str | None) -> tuple[str, str]:
    # The native ``maxlength``/``minlength`` attributes a text control draws for a property's
    # ``maxLength``/``minLength`` (the browser's ``checkValidity`` enforces them, the answer door
    # enforces them again), and a small hint that SHOWS the maximum so the human sees the ceiling:
    # the caller's ``length_hint`` with ``{max}`` replaced by the maximum when set, else "up to
    # {max} characters". Drawn on every text control — the single-line input and the multi-line
    # text area alike.
    attrs = ""
    max_length = prop.get("maxLength")
    min_length = prop.get("minLength")
    if isinstance(max_length, int):
        attrs += f' maxlength="{max_length}"'
    if isinstance(min_length, int):
        attrs += f' minlength="{min_length}"'
    if not isinstance(max_length, int):
        return attrs, ""
    line = (
        length_hint.replace("{max}", str(max_length)) if length_hint is not None else f"up to {max_length} characters"
    )
    return attrs, f'<small class="hint">{html.escape(line)}</small>'


def _textarea_control(
    esc_name: str, req_attr: str, prop: dict[str, Any], value: Any, shape: str, length_hint: str | None
) -> str:
    # A multi-line text control. ``data-kind="string"`` is kept so the submit script posts the
    # typed string; the length bounds and the ceiling hint are drawn by :func:`_length_bounds`, the
    # shape attributes by :func:`shape_attrs`.
    bounds, hint = _length_bounds(prop, length_hint)
    content = html.escape(str(value)) if value is not None else ""
    control = (
        f'<textarea data-field="{esc_name}" data-kind="string" rows="4"{bounds}{req_attr}{shape}>{content}</textarea>'
    )
    return control + hint


def date_range_group(
    start: str,
    end: str,
    field_by_name: dict[str, tuple[dict[str, Any], bool]],
    values: Any,
    field_wording: dict[str, Any],
    times: dict[str, str],
) -> str:
    """A drawable ``rangeStart`` pair as ONE ``<fieldset>`` under a legend naming both ends.

    One column per end, side by side, each holding its native date input (its own ``data-field``,
    bounds, unavailable days, ``required``, prefilled value and second line under its label) and,
    under it, the drawn control of that end's ``timeOf`` time when ``times`` holds one (date name
    -> the time's labelled control). The submit script collects each ``data-field`` exactly as it
    does separate inputs — the answer stays the plain date and time strings.
    """
    properties = {name: prop for name, (prop, _required) in field_by_name.items()}

    def column(name: str) -> str:
        prop, required = field_by_name[name]
        words = field_words(field_wording, name)
        label = html.escape(str(prop.get("title") or name))
        date_input = _date_input(
            attr_value(name),
            required_attr(required, words),
            prop,
            values.get(name),
            shape_attrs(prop, field_word(words, "invalid"), properties),
        )
        hint = _field_hint(_second_line(prop.get("description")))
        return f'<div class="range-end"><label>{label}<br>{hint}{date_input}</label>{times.get(name, "")}</div>'

    start_label = html.escape(str(field_by_name[start][0].get("title") or start))
    end_label = html.escape(str(field_by_name[end][0].get("title") or end))
    legend = f"{start_label} {chr(0x2013)} {end_label}"  # an en dash between the two end labels
    return f'<fieldset class="daterange"><legend>{legend}</legend>{column(start)}{column(end)}</fieldset>'


def _date_input(esc_name: str, req_attr: str, prop: dict[str, Any], value: Any, shape: str) -> str:
    # A native date input carrying its min/max bounds (the picker restricts the range), its shape
    # attributes (:func:`shape_attrs` — a range END's start and span among them) and, as a
    # best-effort client hint, the unavailable dates/weekdays the submit script checks — the
    # server enforces them regardless.
    bounds = ""
    if isinstance(prop.get("minDate"), str):
        bounds += f' min="{attr_value(prop["minDate"])}"'
    if isinstance(prop.get("maxDate"), str):
        bounds += f' max="{attr_value(prop["maxDate"])}"'
    unavailable = prop.get("unavailableDates")
    if isinstance(unavailable, list):
        bounds += f' data-unavailable="{attr_value(json.dumps(unavailable))}"'
    val_attr = f' value="{attr_value(value)}"' if value is not None else ""
    return f'<input data-field="{esc_name}" data-kind="string" type="date"{bounds}{val_attr}{req_attr}{shape}>'


def _field_hint(hint: str | None) -> str:
    # A field's second line (its schema ``description``) as a ``<small class="hint">``, or empty.
    return f'<small class="hint">{html.escape(hint)}</small>' if hint is not None else ""


def _labelled(
    esc_label: str,
    control: str,
    *,
    grouped: bool,
    group_attr: str = "",
    fieldset_class: str = "",
    hint: str | None = None,
) -> str:
    # Wrap a control in its label — a ``<fieldset>``/``<legend>`` for a radio/checkbox/chip group
    # (one label cannot own several inputs), a ``<label>`` for a single control. ``fieldset_class``
    # names the group's style (``chips`` for a chip grid) so the page CSS can draw it as pills. A
    # field's second line (its schema ``description``) renders as a ``<small class="hint">``
    # between the label text and the control.
    hint_html = _field_hint(hint)
    if grouped:
        cls = f' class="{fieldset_class}"' if fieldset_class else ""
        return f"<fieldset{cls}{group_attr}><legend>{esc_label}</legend>{hint_html}{control}</fieldset>"
    return f"<label>{esc_label}<br>{hint_html}{control}</label>"


def _render_array_field(
    esc_name: str,
    esc_label: str,
    req_attr: str,
    prop: dict[str, Any],
    is_required: bool,
    value: Any,
    options: list[dict[str, Any]] | None,
    hint: str | None,
    required_sentence: str | None,
) -> str:
    # An array-of-strings property: a chip grid (``control: chips``) or a checkbox group over its
    # choices, else a one-entry-per-line free text area when it declares none. ``hint`` is the
    # field's second line, drawn under its label. A required group carries the caller's
    # ``required_sentence`` as ``data-required`` when set.
    choices = _array_choices(prop, options)
    if choices is not None:
        group_attr = ""
        if is_required:
            group_attr = ' data-array-required="1"'
            if required_sentence is not None:
                group_attr += f' data-required="{attr_value(required_sentence)}"'

        if prop.get("control") == FormControl.CHIPS:
            return _labelled(
                esc_label,
                _chip_group(esc_name, req_attr, choices, value, multi=True),
                grouped=True,
                group_attr=group_attr,
                fieldset_class="chips",
                hint=hint,
            )
        return _labelled(
            esc_label, _checkbox_group(esc_name, choices, value), grouped=True, group_attr=group_attr, hint=hint
        )
    text = "\n".join(str(item) for item in value) if isinstance(value, list) else ""
    control = f'<textarea data-field="{esc_name}" data-kind="arraytext"{req_attr}>{html.escape(text)}</textarea>'
    return _labelled(esc_label, control, grouped=False, hint=hint)


def _render_string_field(
    esc_name: str,
    esc_label: str,
    req_attr: str,
    prop: dict[str, Any],
    value: Any,
    options: list[dict[str, Any]] | None,
    hint: str | None,
    choice_label: str | None,
    shape: str,
    length_hint: str | None,
) -> str:
    # A string property: a choice (chips / radio group / select), a multi-line text area
    # (``control: textarea``), a native date input, or a plain text input keyed by its format or
    # inputMode. ``hint`` is the field's second line, drawn under its label; ``shape`` the
    # control's shape attributes (:func:`shape_attrs`); ``length_hint`` the caller's ceiling line.
    choices = _string_choices(prop, options)
    if choices is not None:
        if prop.get("control") == FormControl.CHIPS:
            return _labelled(
                esc_label,
                _chip_group(esc_name, req_attr, choices, value, multi=False),
                grouped=True,
                fieldset_class="chips",
                hint=hint,
            )
        if len(choices) <= RADIO_OPTION_THRESHOLD:
            return _labelled(esc_label, _string_radio(esc_name, req_attr, choices, value), grouped=True, hint=hint)
        return _labelled(
            esc_label, _string_select(esc_name, req_attr, choices, value, choice_label), grouped=False, hint=hint
        )
    if prop.get("control") == FormControl.TEXTAREA:
        return _labelled(
            esc_label, _textarea_control(esc_name, req_attr, prop, value, shape, length_hint), grouped=False, hint=hint
        )
    if prop.get("format") == "date":
        return _labelled(esc_label, _date_input(esc_name, req_attr, prop, value, shape), grouped=False, hint=hint)
    val_attr = f' value="{attr_value(value)}"' if value is not None else ""
    bounds, ceiling = _length_bounds(prop, length_hint)
    attrs = f"{_text_input_attrs(prop)}{bounds}{val_attr}{req_attr}{shape}"
    control = f'<input data-field="{esc_name}" data-kind="string" {attrs}>{ceiling}'
    return _labelled(esc_label, control, grouped=False, hint=hint)


def render_field(
    name: str,
    prop: dict[str, Any],
    is_required: bool,
    *,
    value: Any = None,
    options: list[dict[str, Any]] | None = None,
    words: Mapping[str, Any],
    properties: dict[str, Any],
) -> str:
    """Render one subset-validated schema property into an escaped form control.

    A choice (``enum`` or per-send ``options``) renders as a radio group at or below
    :data:`RADIO_OPTION_THRESHOLD` options, a ``<select>`` above it. An array of strings renders
    a checkbox group over its choices (or a one-entry-per-line text area when it declares none).
    A ``format: date`` string renders a native date input with its min/max bounds; ``format:
    email`` the native email input; ``time`` / ``date-time`` render as text (no native control
    emits their value shape). A plain string's ``inputMode`` picks the keyboard (``email``/``url``/
    ``tel`` -> that input type; ``numeric`` / ``decimal`` -> ``type="text"`` with an ``inputmode``
    hint so the value stays the typed string), ``data-kind="string"`` kept for every kind.
    ``boolean`` -> checkbox, ``integer``/``number`` -> number input with its native ``min``/``max``.
    Every text, date and number control carries its shape attributes (:func:`shape_attrs`) — the
    caller's ``invalid`` sentence among them; ``properties`` is the form's properties by name, read
    for the attributes that name another field. ``words`` is the field's
    ``wording.form.fields[name]`` entry: its ``choice_label`` heads a select, its ``required``
    rides every required control, its ``length_hint`` is the ceiling line of a text control, and
    its ``true_label`` / ``false_label`` ride the checkbox for the review readback. The property is pre-validated by
    ``channel_form_fields``; an unexpected type is a server bug and raises ``FormRenderError``.
    """
    esc_name = attr_value(name)
    esc_label = html.escape(str(prop.get("title") or name))
    hint = _second_line(prop.get("description"))
    req_attr = required_attr(is_required, words)
    shape = shape_attrs(prop, field_word(words, "invalid"), properties)
    ptype = prop.get("type")
    if ptype == "array":
        return _render_array_field(
            esc_name, esc_label, req_attr, prop, is_required, value, options, hint, field_word(words, "required")
        )
    if ptype == "string":
        return _render_string_field(
            esc_name,
            esc_label,
            req_attr,
            prop,
            value,
            options,
            hint,
            field_word(words, "choice_label"),
            shape,
            field_word(words, "length_hint"),
        )
    if ptype == "boolean":
        # A checkbox always submits a boolean (checked/unchecked), so the field is always
        # present — no ``required`` attribute, which would force it checked. The caller's yes/no
        # words ride ``data-true-label`` / ``data-false-label`` for the review readback.
        checked = " checked" if value is True else ""
        labels = "".join(
            f' data-{attr}="{attr_value(word)}"'
            for attr, word in (
                ("true-label", field_word(words, "true_label")),
                ("false-label", field_word(words, "false_label")),
            )
            if word is not None
        )
        control = f'<input data-field="{esc_name}" data-kind="boolean" type="checkbox"{labels}{checked}>'
        return _labelled(esc_label, control, grouped=False, hint=hint)
    if ptype in ("integer", "number"):
        step = ' step="1"' if ptype == "integer" else ' step="any"'
        val_attr = f' value="{attr_value(value)}"' if value is not None else ""
        control = (
            f'<input data-field="{esc_name}" data-kind="number" type="number"{step}{number_bounds(prop)}'
            f"{val_attr}{req_attr}{shape}>"
        )
        return _labelled(esc_label, control, grouped=False, hint=hint)
    raise FormRenderError(f"form schema property {name!r} has unsupported type {ptype!r}")
