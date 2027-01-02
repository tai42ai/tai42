"""Answer-schema property → WhatsApp Flow component mapping.

The per-property half of the Flow builder: it maps one answer-schema property (or
one page display block) onto the pieces of Flow JSON that render it — the
identifier-safe component names and human-readable labels, the control classification
(choice / date / text / opt-in), the field control itself, its screen-``data``
declarations and forward-carriers, the display components, and the client-side
visibility wrapper. The choice classification lives in :mod:`tai42_channel_whatsapp.flows_choices`
and a field's or option's second line in :mod:`tai42_channel_whatsapp.flows_second_line`. The
screen/footer assembly and the public ``build_form_flow`` / ``build_flow_data`` entry points consume these builders from
:mod:`tai42_channel_whatsapp.flows`.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any, assert_never

from tai42_contract.channels import ChannelInputError
from tai42_contract.interactions import FormControl, FormInputMode
from tai42_contract.interactions.models import BOOLEAN_WORDS, declared_choices, has_choice_control

from tai42_channel_whatsapp.flows_choices import (
    CHIPS_MAX_CHOICES,
    check_radio_count,
    chips_single_pick,
    choice_component_type,
    draws_boolean_radio,
    draws_chips,
    is_array_of_strings,
    is_choice_field,
)
from tai42_channel_whatsapp.flows_dates import (
    control_bound_decls,
    control_bound_forwards,
    date_bound_bindings,
    draws_calendar_picker,
)
from tai42_channel_whatsapp.flows_second_line import (
    CHIPS_DS_ITEM_EXAMPLE,
    CHIPS_DS_ITEM_PROPERTIES,
    DS_ITEM_EXAMPLE,
    DS_ITEM_PROPERTIES,
    HELPER_TEXT_MAX_CHARS,
    with_helper_text,
)
from tai42_channel_whatsapp.flows_shapes import ERROR_MESSAGE_TYPES, error_binding, helper_word, native_pattern

# Meta injects ``flow_token`` into every Flow response to correlate the reply, so a
# form property of that name is unanswerable on this channel: the reply handler
# strips the key before the answer reaches the door. The mapper refuses it up front.
RESERVED_PROPERTY = "flow_token"

# Meta's grammar for a Flow component ``name`` / screen-``data`` key / ``${data.…}``
# reference: a letter or underscore, then letters, digits, underscores.
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def sanitize_name(key: str) -> str:
    """A property name reduced to Meta's identifier grammar.

    Every character outside ``[A-Za-z0-9_]`` becomes ``_``; a result that is empty or
    starts with a digit is prefixed ``f_`` so it opens with a letter or underscore.
    """
    reduced = re.sub(r"[^A-Za-z0-9_]", "_", key)
    if not reduced or reduced[0].isdigit():
        reduced = f"f_{reduced}"
    return reduced


def component_names(properties: dict[str, Any]) -> dict[str, str]:
    """Map each schema property name to a unique identifier-safe Flow component name.

    Meta accepts a component ``name``, a data key and a ``${data.…}`` reference only in
    the grammar ``[A-Za-z_][A-Za-z0-9_]*``, while a form's answer schema may name a
    property with any character. A key already in the grammar is kept verbatim; any
    other is sanitised by :func:`sanitize_name`. A collision — two keys reducing to the
    same name, a sanitised name equal to a later verbatim key, or a name equal to the
    reserved ``flow_token`` — is disambiguated deterministically in schema order by
    appending ``_2``, ``_3`` … so the first key to claim a name keeps it. Pure and
    order-preserving: the same property list always yields the same map, so a re-send
    and the inbound decode recompute an identical map from the same schema.
    """
    used: set[str] = set()
    mapping: dict[str, str] = {}
    for key in properties:
        base = key if _IDENTIFIER_RE.match(key) else sanitize_name(key)
        candidate = base
        suffix = 2
        while candidate in used or candidate == RESERVED_PROPERTY:
            candidate = f"{base}_{suffix}"
            suffix += 1
        used.add(candidate)
        mapping[key] = candidate
    return mapping


def field_label(name: str, prop: Any) -> str:
    """The human-facing label for a field: its schema ``title`` when a non-empty string, else the property name.

    The one definition both the rendered control label and the completion-payload key
    (:func:`payload_labels`) use, so each completion key is exactly the label shown on its
    field. A ``title`` that is not a string, or is empty or whitespace-only, counts as absent,
    so the property name is used instead and no label or key is blank.
    """
    title = prop.get("title") if isinstance(prop, dict) else None
    return title if isinstance(title, str) and title.strip() else name


def payload_labels(properties: dict[str, Any]) -> dict[str, str]:
    """Map each schema property name to a unique human-readable completion-payload label.

    The terminal ``complete`` action is keyed by these labels — the label each field's control
    shows (its ``title`` when a non-empty string, else the property key; :func:`field_label`).
    A collision — two properties
    sharing a label, or a label equal to the reserved ``flow_token`` (the correlation token Meta
    injects into every ``nfm_reply``, which the inbound decode strips before the answer reaches
    the door) — is disambiguated deterministically in schema order by appending ``_2``, ``_3`` …
    (the same convention :func:`component_names` uses for names), so the first property to claim a
    label keeps it and no completion key ever clashes with the correlation token. Pure,
    order-preserving and injective: the same property list always yields the same map, so a
    re-send and the inbound decode recompute an identical map from the schema alone and the
    reverse (label → key) is lossless.
    """
    used: set[str] = set()
    mapping: dict[str, str] = {}
    for name, prop in properties.items():
        base = field_label(name, prop)
        candidate = base
        suffix = 2
        while candidate in used or candidate == RESERVED_PROPERTY:
            candidate = f"{base}_{suffix}"
            suffix += 1
        used.add(candidate)
        mapping[name] = candidate
    return mapping


def _chips_component(cname: str, label: str, required: bool, prop: dict[str, Any], init: str) -> dict[str, Any]:
    """A ``ChipsSelector`` for a ``control: chips`` choice field.

    A string enum is SINGLE-pick (``max-selected-items: 1``); its value is a one-element list,
    decoded back to the string. An array of strings is MULTI-pick: ``min/max-selected-items`` come
    from the modeled ``minItems``/``maxItems`` (a required array with no ``minItems`` floor demands
    at least one pick; an absent ``maxItems`` is Meta's 20 ceiling). Both read the per-send option
    list (``data-source``) and prefill (``init-value``, an array).
    """
    component: dict[str, Any] = {
        "type": "ChipsSelector",
        "name": cname,
        "label": label,
        "required": required,
        "data-source": f"${{data.{cname}__ds}}",
        "init-value": init,
    }
    if is_array_of_strings(prop):
        min_items = prop.get("minItems")
        max_items = prop.get("maxItems")
        if isinstance(min_items, int) and not isinstance(min_items, bool):
            component["min-selected-items"] = min_items
        elif required:
            component["min-selected-items"] = 1
        component["max-selected-items"] = (
            max_items if isinstance(max_items, int) and not isinstance(max_items, bool) else CHIPS_MAX_CHOICES
        )
    else:
        component["max-selected-items"] = 1
    return component


def _calendar_component(cname: str, label: str, required: bool, init: str) -> dict[str, Any]:
    """A single-mode ``CalendarPicker`` for a date field, before its bound bindings.

    A date field no choice draws (:func:`~tai42_channel_whatsapp.flows_dates.draws_calendar_picker`)
    draws this control: unlike Meta's ``DatePicker`` it carries ``required``, a
    ``helper-text`` and an ``error-message``. The drawn control binds each bound the schema declares
    to its carrier (:func:`dynamic_component`). The control sets and returns a ``YYYY-MM-DD``
    string. A range pairing drawn as two controls has its span (``minDays``/``maxDays``) checked at
    the data endpoint and the answer door, so the submitted answer stays the two scalar date fields.
    """
    return {
        "type": "CalendarPicker",
        "name": cname,
        "label": label,
        "mode": "single",
        "required": required,
        "init-value": init,
    }


def _sibling_depends_on(fields: list[str], properties: dict[str, Any], pair: set[str]) -> bool:
    """Whether any field OTHER than the pair itself has a ``visibleWhen`` naming either end of the pair.

    A controller reference to a merged pair's end would read the one range control's OBJECT value as
    a scalar (same screen) or a carrier the merged-away end never emits (an earlier screen), so a pair
    any other field depends on is NOT merged — it draws as two separate date controls instead.
    """
    for name in fields:
        if name in pair:
            continue
        prop = properties.get(name)
        predicate = prop.get("visibleWhen") if isinstance(prop, dict) else None
        if isinstance(predicate, dict) and predicate.get("field") in pair:
            return True
    return False


def range_pairs(
    this_fields: list[str], properties: dict[str, Any], option_fields: set[str], has_review_page: bool = False
) -> dict[str, str]:
    """The ``END name -> START name`` map for every ``rangeStart`` pair drawable as ONE range control.

    A ``rangeStart`` pair (the END names its START) draws as one :func:`calendar_range_component`
    when both ends sit on THIS screen, both draw a ``CalendarPicker``
    (:func:`~tai42_channel_whatsapp.flows_dates.draws_calendar_picker`: ``format: date`` and no
    choice, ``option_fields`` the send's option-bearing fields), both carry the SAME ``visibleWhen``
    (both absent or deep-equal) and it is not shown for several values, and no OTHER field anywhere
    in the form has a ``visibleWhen`` naming either end (:func:`_sibling_depends_on`, checked over
    all ``properties`` so a dependant on a later screen degrades the pair too). Any pair failing a
    condition is omitted — it draws as two date controls, the documented degrade. This is the ONE
    authority on "merged here"; the screen builder, the per-send data, the footers and the inbound
    decode all consult it, so every surface's merge decision agrees and no object value is ever read
    where a scalar is expected.

    ``has_review_page`` disables EVERY merge for the form: a ``review`` page reads each field's scalar
    ``${data.<name>__val}`` carrier back into a text line, and a merged range START's ``__val`` is the
    range OBJECT ``{start-date, end-date}`` — which Meta's text interpolation cannot render (an
    un-publishable / garbled readback). So when the form carries a review page the pair draws as two
    date controls, whose scalar ``__val`` carriers the readback renders correctly (the documented
    degrade).
    """
    if has_review_page:
        return {}
    on_screen = set(this_fields)
    merges: dict[str, str] = {}
    for end in this_fields:
        end_prop = properties.get(end)
        if not isinstance(end_prop, dict):
            continue
        start = end_prop.get("rangeStart")
        if not isinstance(start, str) or start not in on_screen:
            continue
        start_prop = properties.get(start)
        if (
            not isinstance(start_prop, dict)
            or not draws_calendar_picker(end, end_prop, option_fields)
            or not draws_calendar_picker(start, start_prop, option_fields)
        ):
            continue
        shared = end_prop.get("visibleWhen")
        if shared != start_prop.get("visibleWhen") or _splits_into_variants(shared):
            # The two ends must share the SAME predicate, and a shared predicate shown for several
            # values (a multi-entry ``in``) draws the pair as two date controls. A pair whose own
            # predicate is single-valued merges even under a controller drawn per case: it then
            # draws one range control per inherited case.
            continue
        if _sibling_depends_on(list(properties), properties, {start, end}):
            continue
        merges[end] = start
    return merges


def _splits_into_variants(predicate: Any) -> bool:
    # Whether a ``visibleWhen`` predicate renders as several per-value cases — a multi-entry ``in``
    # (Meta's ``||`` cannot test membership, so each value becomes its own ``If`` branch). An
    # ``equals``/``notEmpty`` or a single-entry ``in`` is one case.
    return isinstance(predicate, dict) and isinstance(predicate.get("in"), list) and len(predicate["in"]) > 1


def _range_span(end_prop: dict[str, Any]) -> dict[str, Any]:
    # ``min-days``/``max-days`` from the END's span. The platform span is the INCLUSIVE day count
    # ``(end - start).days + 1``; Meta's ``min-days``/``max-days`` count the DIFFERENCE, so each is
    # the platform value minus one. A ``minDays`` of 0 or 1 is no real floor and emits no ``min-days``.
    out: dict[str, Any] = {}
    min_days = end_prop.get("minDays")
    max_days = end_prop.get("maxDays")
    if isinstance(min_days, int) and not isinstance(min_days, bool) and min_days > 1:
        out["min-days"] = min_days - 1
    if isinstance(max_days, int) and not isinstance(max_days, bool) and max_days >= 1:
        out["max-days"] = max_days - 1
    return out


def range_value_type_decl() -> dict[str, Any]:
    """The screen-``data`` type declaration for a merged range control's value — an object of two date strings."""
    return {
        "type": "object",
        "properties": {"start-date": {"type": "string"}, "end-date": {"type": "string"}},
        "__example__": {"start-date": "", "end-date": ""},
    }


def calendar_range_component(
    start_name: str,
    end_name: str,
    start_prop: dict[str, Any],
    end_prop: dict[str, Any],
    required_start: bool,
    required_end: bool,
    start_cname: str,
) -> dict[str, Any]:
    """A range-mode ``CalendarPicker`` for a ``rangeStart`` pair drawn as ONE control.

    Emitted at the START's position and keyed by the START's component name; the END emits no
    control. ``label`` and ``required`` are each the paired object Meta's range mode takes
    (``{start-date, end-date}``), so the two ends carry their own titles and required flags. The
    ``error-message`` is ONE binding to the START's ``__err`` screen-data key, declared as the object
    ``{start-date, end-date}`` that carries each end's error text (Meta's validator refuses a binding
    per end). Each bound either end declares binds the START's carrier, whose per-send value is never
    looser than either end's; the span rides the END's ``minDays``/``maxDays`` (:func:`_range_span`).
    The value is the object ``{start-date, end-date}``; the inbound decode splits it back onto the
    two schema date keys, so the submitted answer stays the two scalar date strings.
    """
    component: dict[str, Any] = {
        "type": "CalendarPicker",
        "name": start_cname,
        "label": {"start-date": field_label(start_name, start_prop), "end-date": field_label(end_name, end_prop)},
        "mode": "range",
        "required": {"start-date": required_start, "end-date": required_end},
        "init-value": f"${{data.{start_cname}__init}}",
    }
    component.update(date_bound_bindings(start_cname, start_prop, end_prop, floored=False))
    component.update(_range_span(end_prop))
    component["error-message"] = error_binding(start_cname)
    return component


def split_range_values(properties: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    """Split a merged range control's object value back onto its two schema date keys.

    A ``rangeStart`` pair merged into one range control returns its value as ``{start-date,
    end-date}`` under the START's schema key; this maps the two members onto the START key and the
    END key (the property whose ``rangeStart`` names the START), leaving the answer the two scalar
    date strings. A pair drawn as two controls carries two scalar values already (no object), so it
    passes through untouched. Unknown/malformed objects are left as-is for the door to refuse.
    """
    out = dict(values)
    for end_name, end_prop in properties.items():
        start = end_prop.get("rangeStart") if isinstance(end_prop, dict) else None
        if not isinstance(start, str):
            continue
        obj = out.get(start)
        if isinstance(obj, dict) and ("start-date" in obj or "end-date" in obj):
            out[start] = obj.get("start-date", "")
            out[end_name] = obj.get("end-date", "")
    return out


def _checkbox_component(cname: str, label: str, required: bool, prop: dict[str, Any], init: str) -> dict[str, Any]:
    """A ``CheckboxGroup`` for a multiple-choice (array-of-strings) field.

    Reads the per-send option list (``data-source``) and prefill (``init-value``, an array).
    ``min/max-selected-items`` come from the modeled ``minItems``/``maxItems`` bounds; a
    required array with no ``minItems`` floor demands at least one pick (``min-selected-items: 1``).
    """
    component: dict[str, Any] = {
        "type": "CheckboxGroup",
        "name": cname,
        "label": label,
        "required": required,
        "data-source": f"${{data.{cname}__ds}}",
        "init-value": init,
    }
    min_items = prop.get("minItems")
    max_items = prop.get("maxItems")
    if isinstance(min_items, int) and not isinstance(min_items, bool):
        component["min-selected-items"] = min_items
    elif required:
        component["min-selected-items"] = 1
    if isinstance(max_items, int) and not isinstance(max_items, bool):
        component["max-selected-items"] = max_items
    return component


def _text_input_component(
    name: str, cname: str, label: str, required: bool, prop: dict[str, Any], init: str
) -> dict[str, Any]:
    """A ``TextInput`` for a ``string`` field, drawing the keyboard its ``inputMode`` names.

    The platform ``inputMode`` hint (the open HTML ``inputmode`` vocabulary) selects Meta's
    ``input-type``: ``numeric`` and ``decimal`` draw the numeric keypad (``number`` — its keypad
    admits a decimal separator), ``tel`` the phone keypad (``phone``), ``email`` the email keyboard
    (``email``). ``url`` has no Meta ``input-type`` (its set is text|number|email|password|passcode|
    phone), so it DEGRADES to the plain text field here — named explicitly below, never a silent
    fallthrough; the kind is still honoured on surfaces that draw it. ``text`` and an absent
    ``inputMode`` are the plain text field, byte-identical to a string field carrying no hint.

    ``inputMode`` only chooses the keyboard: the value always arrives as the typed string and is
    never coerced. The map is exhaustive over :class:`FormInputMode` (``assert_never``), so a value
    added to the platform later is a type error here until this channel decides its rendering. A
    value the enum cannot construct raises :class:`ChannelInputError` naming the property.

    A declared ``maxLength``/``minLength`` is drawn as Meta's ``max-chars``/``min-chars`` on the
    single-line field (Meta otherwise caps an unbounded ``TextInput`` at 80 characters), so an
    author's length bound holds on this surface instead of being silently cut to the vendor default.
    """
    plain: dict[str, Any] = {"type": "TextInput", "name": cname, "label": label, "required": required}
    length = _length_attrs(prop)
    if prop.get("format") == "email":
        # ``format: email`` draws the email keyboard (the subset refuses an ``inputMode`` beside it);
        # the address shape itself is checked at the data endpoint.
        return {**plain, "input-type": "email", **length, "init-value": init}
    raw = prop.get("inputMode")
    if raw is None:
        return {**plain, **length, "init-value": init}
    try:
        mode = FormInputMode(raw)
    except ValueError as exc:
        raise ChannelInputError(
            f"form property {name!r}: unsupported inputMode {raw!r} — a text field allows only "
            "text, numeric, decimal, tel, email, url"
        ) from exc
    match mode:
        case FormInputMode.TEXT:
            return {**plain, **length, "init-value": init}
        case FormInputMode.URL:
            # Meta's TextInput has no ``url`` input-type, so ``url`` degrades to the plain text field.
            return {**plain, **length, "init-value": init}
        case FormInputMode.NUMERIC | FormInputMode.DECIMAL:
            # Meta's numeric keypad (``input-type: number``) admits a decimal separator, so both
            # the whole-number and decimal keyboards map to it.
            input_type = "number"
        case FormInputMode.TEL:
            input_type = "phone"
        case FormInputMode.EMAIL:
            input_type = "email"
        case _:
            assert_never(mode)
    return {**plain, "input-type": input_type, **length, "init-value": init}


def _length_attrs(prop: dict[str, Any]) -> dict[str, Any]:
    """Meta's ``max-chars``/``min-chars`` from a string property's ``maxLength``/``minLength``, when declared."""
    attrs: dict[str, Any] = {}
    max_length = prop.get("maxLength")
    min_length = prop.get("minLength")
    if isinstance(max_length, int) and not isinstance(max_length, bool):
        attrs["max-chars"] = max_length
    if isinstance(min_length, int) and not isinstance(min_length, bool):
        attrs["min-chars"] = min_length
    return attrs


def _textarea_component(cname: str, label: str, required: bool, prop: dict[str, Any], init: str) -> dict[str, Any]:
    """A multi-line ``TextArea`` for a ``control: textarea`` string field.

    Meta's ``TextArea`` carries ``max-length`` (drawn from a declared ``maxLength``, else Meta
    defaults it to 600 characters) but has no ``input-type`` and no ``min-length`` — so a
    ``textarea`` never carries an ``inputMode`` (the schema refuses the combination) and its only
    drawn bound is the maximum.
    """
    component: dict[str, Any] = {"type": "TextArea", "name": cname, "label": label, "required": required}
    max_length = prop.get("maxLength")
    if isinstance(max_length, int) and not isinstance(max_length, bool):
        component["max-length"] = max_length
    component["init-value"] = init
    return component


def _choice_component(cname: str, label: str, required: bool, prop: dict[str, Any], init: str) -> dict[str, Any]:
    """The Flow control a dynamic (``data-source``) choice property renders as.

    A ``control: chips`` choice renders as a ``ChipsSelector`` for Meta's 2..20 choices, else
    DEGRADES to the shape's default control (named, documented); a property with no ``chips`` draws
    the default. The default is a ``CheckboxGroup`` for an array of strings, and for a string a
    ``RadioButtonsGroup`` (short enum, or ``control: radio``) / ``Dropdown`` (longer, or
    ``control: dropdown``).
    """
    if draws_chips(prop):
        return _chips_component(cname, label, required, prop, init)
    if is_array_of_strings(prop):
        return _checkbox_component(cname, label, required, prop, init)
    return {
        "type": choice_component_type(prop),
        "name": cname,
        "label": label,
        "required": required,
        "data-source": f"${{data.{cname}__ds}}",
        "init-value": init,
    }


def _string_component(
    name: str, cname: str, label: str, required: bool, prop: dict[str, Any], init: str
) -> dict[str, Any]:
    """The control a plain (non-choice, non-date) ``string`` field renders as.

    A ``control: textarea`` draws a multi-line ``TextArea``; no control draws the single-line
    ``TextInput`` (whose keyboard its ``inputMode`` selects). A choice control never reaches here — a
    string that asks for one is a choice field, drawn above — so it is refused loudly rather than
    silently drawn as plain text. The match is
    exhaustive over :class:`FormControl` (``assert_never``), so a control added to the platform later
    is a type error here until this channel decides how a plain string draws it.
    """
    raw = prop.get("control")
    if raw is None:
        return _text_input_component(name, cname, label, required, prop, init)
    control = FormControl(raw)
    match control:
        case FormControl.TEXTAREA:
            return _textarea_component(cname, label, required, prop, init)
        case FormControl.CHIPS | FormControl.DROPDOWN | FormControl.RADIO:
            raise ChannelInputError(f"form property {name!r}: control '{control}' draws a choice, not plain text")
        case _:
            assert_never(control)


def dynamic_component(
    name: str,
    prop: dict[str, Any],
    required: bool,
    option_fields: set[str],
    names: dict[str, str],
    invalid: str | None = None,
    *,
    floored: bool,
    boolean_words: tuple[str, str] = BOOLEAN_WORDS,
) -> dict[str, Any]:
    """One Flow field component for the dynamic (per-send) form.

    The component ``name`` and its data references are the identifier-safe name ``names`` maps the
    schema key to; the label keeps the property ``title`` (else the raw property name). Every
    control reads its ``init-value`` from the screen ``data`` model and a choice field reads a
    dynamic ``data-source``, so the send injects the values/options. An array of strings renders a
    CheckboxGroup, a short string enum (or ``control: radio``) a RadioButtonsGroup (else, or under
    ``control: dropdown``, a Dropdown), and a ``format: date`` field a CalendarPicker binding each
    bound the schema declares (``min-date``/``max-date``, excluded explicit dates as
    ``unavailable-dates``, excluded weekdays dropped from ``include-days``) to its screen-data
    carrier, whose value each send carries
    (:func:`~tai42_channel_whatsapp.flows_dates.date_bound_bindings`; a ``floored`` date-range END's
    ``min-date`` to the floor its START gives it,
    :func:`~tai42_channel_whatsapp.flows_dates.floor_ends`). Raises ``ChannelInputError`` naming a
    property outside the supported subset. A field's second line (its schema ``description``) rides
    the control as ``helper-text`` where Meta allows it (:func:`with_helper_text`); elsewhere
    :func:`field_caption` draws it beside the control.

    A boolean's two radio buttons are drawn in ``boolean_words``, its true word first.

    A shape Meta checks with a ``pattern`` (:func:`~tai42_channel_whatsapp.flows_shapes.native_pattern`)
    is drawn on the control with the ``helper-text`` Meta then requires — the field's second line,
    else the caller's ``invalid`` sentence, else this channel's helper word for the shape. A control that
    can show an error binds ``error-message`` to its ``__err`` screen-data key.
    """
    control = field_control(name, prop, required, option_fields, names)
    if control["type"] == "CalendarPicker":
        control.update(date_bound_bindings(names[name], prop, floored=floored))
    if draws_boolean_radio(prop):
        control["data-source"] = [
            {"id": answer, "title": word} for answer, word in zip(("true", "false"), boolean_words, strict=True)
        ]
    component = with_helper_text(name, control, prop)
    drawn = native_pattern(prop, component)
    if drawn is not None:
        component["pattern"] = drawn.pattern
        if "helper-text" not in component:
            helper = invalid or helper_word(drawn.kind, drawn.params)
            if len(helper) > HELPER_TEXT_MAX_CHARS:
                raise ChannelInputError(
                    f"form property {name!r} invalid sentence is {len(helper)} characters; WhatsApp caps the "
                    f"helper text a pattern field requires at {HELPER_TEXT_MAX_CHARS}"
                )
            component["helper-text"] = helper
    if component["type"] in ERROR_MESSAGE_TYPES:
        component["error-message"] = error_binding(names[name])
    return component


def field_control(
    name: str,
    prop: dict[str, Any],
    required: bool,
    option_fields: set[str],
    names: dict[str, str],
) -> dict[str, Any]:
    """The bare Flow control for one field (see :func:`dynamic_component`), before its second line.

    A ``CalendarPicker`` comes without its date-bound bindings and a boolean's radio buttons without
    their two words, which only the drawn control carries.
    """
    label = field_label(name, prop)
    cname = names[name]
    prop_type = prop.get("type")
    init = f"${{data.{cname}__init}}"
    declared = declared_choices(prop)
    if declared is not None:
        check_radio_count(name, prop, len(declared))
    if is_array_of_strings(prop):
        if declared is None and name not in option_fields and not has_choice_control(prop):
            raise ChannelInputError(
                f"form property {name!r}: a multiple-choice (array of strings) field needs an 'items' enum, "
                "per-send options or a choice control to render as a CheckboxGroup"
            )
        return _choice_component(cname, label, required, prop, init)
    if is_choice_field(name, prop, option_fields):
        return _choice_component(cname, label, required, prop, init)
    if draws_calendar_picker(name, prop, option_fields):
        return _calendar_component(cname, label, required, init)
    if prop_type == "string":
        return _string_component(name, cname, label, required, prop, init)
    if prop_type == "boolean":
        ctype = "RadioButtonsGroup" if draws_boolean_radio(prop) else "OptIn"
        return {"type": ctype, "name": cname, "label": label, "required": required, "init-value": init}
    if prop_type in ("integer", "number"):
        return {
            "type": "TextInput",
            "name": cname,
            "label": label,
            "required": required,
            "input-type": "number",
            "init-value": init,
        }
    raise ChannelInputError(
        f"form property {name!r}: unsupported schema type {prop_type!r} — a form field must be "
        "string, string+enum, an array of strings, boolean, integer, or number (no nested objects, "
        "arrays of non-strings, or unions)"
    )


def value_type_decl(prop: dict[str, Any]) -> dict[str, Any]:
    """The screen-``data`` type declaration for a field's value.

    Boolean for an OptIn, array for a CheckboxGroup, else a string.
    Used both for a field's ``init-value`` source and for a value collected on an earlier
    screen and forwarded to completion, so the declared type always matches the control.
    """
    prop_type = prop.get("type")
    if prop_type == "boolean" and not draws_boolean_radio(prop):
        return {"type": "boolean", "__example__": False}
    if prop_type == "array" or chips_single_pick(prop):
        # A single-pick ChipsSelector carries a one-element LIST, so a ``string`` chips field's
        # value is array-typed exactly like a multiple-choice field (decoded back to the string).
        return {"type": "array", "items": {"type": "string"}, "__example__": []}
    return {"type": "string", "__example__": ""}


def number_keypads(properties: dict[str, Any], option_fields: set[str]) -> frozenset[str]:
    """The fields drawn as a ``TextInput`` with the number keypad.

    Meta checks ``${form.<field>}`` of one as a number when a Flow is published and hands on a text when it
    runs, so no screen-``data`` type fits its value on a ``navigate``.
    """
    return frozenset(
        name
        for name, prop in properties.items()
        if field_control(name, prop, False, option_fields, {name: name}).get("input-type") == "number"
    )


def number_read_fields(screen_fields: list[str], keypads: frozenset[str], *, endpoint: bool) -> frozenset[str]:
    """The fields whose value the screen of ``screen_fields`` reads as a number, which Meta compares with one only.

    ``keypads`` are the form's :func:`number_keypads`. A static form reads each in place on every screen. In an
    endpoint-driven form a screen reads its own so, and an earlier screen's from its carrier, a text the data
    endpoint fills.
    """
    return keypads.intersection(screen_fields) if endpoint else keypads


def compared_as_held(value: Any, prop: dict[str, Any], as_number: bool) -> Any:
    """A value a ``visibleWhen`` names, spelled as the control of its controlling field ``prop`` holds it.

    A yes/no drawn as two radio buttons and a number in its carrier are texts; a digits text on the number keypad is
    a number where ``as_number`` says Meta reads it so, ``007`` being ``7`` there. Any other value stays as written:
    Meta refuses a comparison of two kinds when the Flow is published.
    """
    if as_number and isinstance(value, str) and prop.get("type") == "string":
        try:
            number = float(value)
        except ValueError:
            return value
        return int(number) if number.is_integer() else number
    held_as_text = not as_number and value_type_decl(prop)["type"] == "string"
    if held_as_text and prop.get("type") != "string" and not isinstance(value, str):
        return json.dumps(value)
    return value


def compared_value_decl(value: Any, prop: dict[str, Any], as_number: bool) -> dict[str, Any]:
    """The screen-``data`` type declaration of a value a ``visibleWhen`` names, by the value's own kind."""
    held = compared_as_held(value, prop, as_number)
    if isinstance(held, bool):
        return {"type": "boolean", "__example__": False}
    if isinstance(held, (int, float)):
        return {"type": "number", "__example__": 0}
    if isinstance(held, list):
        return {"type": "array", "items": {"type": "string"}, "__example__": []}
    return {"type": "string", "__example__": ""}


def choice_list_decl(prop: dict[str, Any]) -> dict[str, Any]:
    """The screen-``data`` declaration of a choice field's dynamic ``data-source`` list."""
    chips = draws_chips(prop)
    return {
        "type": "array",
        "items": {
            "type": "object",
            "properties": copy.deepcopy(CHIPS_DS_ITEM_PROPERTIES if chips else DS_ITEM_PROPERTIES),
        },
        "__example__": copy.deepcopy(CHIPS_DS_ITEM_EXAMPLE if chips else DS_ITEM_EXAMPLE),
    }


@dataclass(frozen=True)
class CarriedField:
    """One form field as the screens' data carries it.

    ``component`` is its identifier-safe component name, which keys every carrier. ``range_end`` is the END's
    definition where the field is a merged range START; ``floored`` marks a date-range END whose picker draws
    the floor its START gives.
    """

    name: str
    component: str
    prop: dict[str, Any]
    option_fields: set[str]
    range_end: dict[str, Any] | None
    floored: bool


def field_data_decls(field: CarriedField) -> dict[str, Any]:
    """The screen-``data`` declarations a field needs where it is RENDERED.

    Its ``init-value`` source, for a choice field its dynamic ``data-source``, and for a date field
    the bound carriers its ``CalendarPicker`` binds
    (:func:`~tai42_channel_whatsapp.flows_dates.control_bound_decls`; a ``floored`` date-range
    END's floor among them) — keyed by the field's ``component`` name. A merged range START declares
    its ``init`` as the range object (two date strings), the pair's bound carriers, and no
    ``data-source``.
    """
    cname = field.component
    init_decl = range_value_type_decl() if field.range_end is not None else value_type_decl(field.prop)
    decls: dict[str, Any] = {f"{cname}__init": init_decl}
    if field.range_end is None and is_choice_field(field.name, field.prop, field.option_fields):
        decls[f"{cname}__ds"] = choice_list_decl(field.prop)
    decls.update(
        control_bound_decls(field.name, cname, field.prop, field.option_fields, field.range_end, floored=field.floored)
    )
    return decls


def forward_field_data(field: CarriedField) -> dict[str, str]:
    """The navigate-payload entries that carry a downstream field's ``init``/``ds`` and bounds on to the next screen.

    They enter only at the entry screen, so each step re-forwards the ones its successors
    still need — keyed by the field's ``component`` name. The bounds are the carriers the field's
    ``CalendarPicker`` binds
    (:func:`~tai42_channel_whatsapp.flows_dates.control_bound_forwards`); a merged range START
    forwards the pair's.
    """
    cname = field.component
    forwarded = {f"{cname}__init": f"${{data.{cname}__init}}"}
    if is_choice_field(field.name, field.prop, field.option_fields):
        forwarded[f"{cname}__ds"] = f"${{data.{cname}__ds}}"
    forwarded.update(
        control_bound_forwards(
            field.name, cname, field.prop, field.option_fields, field.range_end, floored=field.floored
        )
    )
    return forwarded


def display_component(block: dict[str, Any], slots: dict[str, str]) -> dict[str, Any]:
    """One Flow display component (TextHeading / TextBody / Image) for a page display element.

    A static block carries its own ``text``/``src``; a slotted block reads ``${data.<slot>}``,
    which starts as the block's own content (or empty when it carries none) and a reaction may
    replace while the form is open. An image maps to the vendor
    ``Image`` (base64 ``src`` + ``alt-text``), a heading to ``TextHeading``, a body to ``TextBody``.
    """
    kind = block.get("kind")
    slot = block.get("slot")
    content = f"${{data.{slots[slot]}}}" if isinstance(slot, str) else block.get(display_content_member(block))
    if kind == "image":
        component: dict[str, Any] = {"type": "Image", "src": content}
        if isinstance(block.get("alt"), str):
            component["alt-text"] = block["alt"]
        return component
    return {"type": "TextHeading" if kind == "heading" else "TextBody", "text": content}


def display_content_member(block: dict[str, Any]) -> str:
    """The display block member that holds its own content: ``src`` for an image, ``text`` for a heading or body."""
    return "src" if block.get("kind") == "image" else "text"
