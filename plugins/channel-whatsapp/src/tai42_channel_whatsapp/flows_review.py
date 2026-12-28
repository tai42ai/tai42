"""What a review screen of a WhatsApp Flow draws: the fields of the screens before it, each with its value."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_contract.channels import ChannelInputError
from tai42_kit.interactions import drawing_order

from tai42_channel_whatsapp.flows_choices import draws_boolean_radio, is_choice_field
from tai42_channel_whatsapp.flows_components import field_control, field_label
from tai42_channel_whatsapp.flows_expressions import joined
from tai42_channel_whatsapp.flows_screen_data import RenderSpec
from tai42_channel_whatsapp.flows_visibility import earlier_ref, emit_field_variants

# A boolean's readback and its two radio buttons, when the caller sets no words.
TRUE_LABEL = "Yes"
FALSE_LABEL = "No"

# Meta's ``TextBody.text`` cap. A review readback line over it is refused loudly at build (never truncated).
_TEXT_BODY_MAX_CHARS = 4096
# Meta's cap on the components of one screen.
_SCREEN_MAX_COMPONENTS = 50


def check_review_count(title: str, count: int) -> None:
    """Refuse a review page of ``count`` components when Meta's screen cannot hold them, naming the page."""
    if count > _SCREEN_MAX_COMPONENTS:
        raise ChannelInputError(
            f"form page {title!r}: the review draws {count} components, one per field (one per value for a field "
            f"shown for several) beside the page's own and its button; WhatsApp draws at most "
            f"{_SCREEN_MAX_COMPONENTS} on a screen"
        )


def review_readback(
    earlier_fields: list[str],
    spec: RenderSpec,
    shown_variants: Mapping[str, list[tuple[str, list[str]]]],
    number_refs: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """The readback of a review screen: each field of the screens before it, its label and value.

    A field is drawn under the conditions its own screen showed it by, its ``shown_variants``: one not shown has
    no line, and one shown for several values has a component per value.

    Each field's value rides forward as its ``__val`` carrier, but for a number keypad of ``number_refs``, which holds
    the reference it is read by in place. A choice field is its own control
    drawn again, disabled, with the list and the picks the person had: only a selection control
    knows the names of its picks. Any other field is a text line joining its label and its
    value. A boolean's line is instead an ``If`` on its value choosing one of two literal
    ``TextBody`` lines, the label with the caller's
    ``true_label`` / ``false_label`` (else ``Yes`` / ``No``) baked into the Flow JSON, or under
    conditions of its own the same texts, each with its ``visible`` (:func:`_visible_texts`). The
    platform renders the readback from the schema labels — no per-form chrome. The components come in drawing
    order, each ``timeOf`` time right after its date. A line over Meta's ``TextBody`` cap raises
    ``ChannelInputError`` naming the field.
    """
    lines: list[dict[str, Any]] = []
    for name in drawing_order(earlier_fields, spec.properties):
        if name in spec.range_merges:  # a merged END carries no value of its own
            continue
        if is_choice_field(name, spec.properties[name], spec.option_fields):
            lines.extend(emit_field_variants(_read_only_choice(name, spec), shown_variants[name]))
            continue
        label = field_label(name, spec.properties[name])
        value_ref = earlier_ref(name, spec.names, number_refs or {})
        if spec.properties[name].get("type") == "boolean":
            true_word, false_word = spec.boolean_words.get(name, (TRUE_LABEL, FALSE_LABEL))
            true_text = _readback_text(name, f"{label}: {true_word}")
            false_text = _readback_text(name, f"{label}: {false_word}")
            if draws_boolean_radio(spec.properties[name]):
                # Two radios may be left unpicked, which reads back as no answer, never as the false word.
                readings = [
                    (f"{value_ref} == 'true'", true_text),
                    (f"{value_ref} == 'false'", false_text),
                    (f"{value_ref} == ''", _readback_text(name, f"{label}: ")),
                ]
            else:
                readings = [(value_ref, true_text), (f"{value_ref} == false", false_text)]
            conditional = any(conditions for _, conditions in shown_variants[name])
            first, *others = _visible_texts(readings) if conditional else [_boolean_line(readings)]
            lines.extend(emit_field_variants(first, shown_variants[name], others))
        else:
            line = {"type": "TextBody", "text": _readback_text(name, joined(f"{label}: ", value_ref))}
            lines.extend(emit_field_variants(line, shown_variants[name]))
    return lines


def _boolean_line(readings: list[tuple[str, str]]) -> dict[str, Any]:
    # A boolean's line: the text of the first of its ``readings`` (a test of its value, a text) that holds,
    # the last one's when no other does.
    *tested, (_, last_text) = readings
    line: dict[str, Any] = {"type": "TextBody", "text": last_text}
    for test, text in reversed(tested):
        line = {"type": "If", "condition": test, "then": [{"type": "TextBody", "text": text}], "else": [line]}
    return line


def _visible_texts(readings: list[tuple[str, str]]) -> list[dict[str, Any]]:
    # The texts of a conditional boolean, each shown by its own ``visible``: its conditions may take all three
    # ``If`` components Meta nests. An expression stands between backticks, a lone reference does not.
    return [
        {"type": "TextBody", "text": text, "visible": f"`{test}`" if " " in test else test} for test, text in readings
    ]


def _readback_text(name: str, text: str) -> str:
    # A review readback line, refused loudly when Meta's TextBody cannot carry it.
    if len(text) > _TEXT_BODY_MAX_CHARS:
        raise ChannelInputError(
            f"form property {name!r}: review readback line is {len(text)} characters; WhatsApp caps a text "
            f"body at {_TEXT_BODY_MAX_CHARS}"
        )
    return text


def _read_only_choice(name: str, spec: RenderSpec) -> dict[str, Any]:
    # The field's own control showing its picks. Never ``required``: a choice left unpicked could
    # not be picked here, and would hold the page's button.
    control = field_control(name, spec.properties[name], False, spec.option_fields, spec.names)
    return {**control, "init-value": f"${{data.{spec.names[name]}__val}}", "enabled": False}
