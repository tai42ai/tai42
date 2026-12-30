"""The fields a form hides leave its values at every depth."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_kit.interactions import entered_form, shown_values
from tai42_kit.interactions.form_values import FormValues

_TEXT = {"type": "string"}


def _group(**fields: Any) -> dict[str, Any]:
    return {"type": "object", "properties": fields}


def _when(value: str, prop: dict[str, Any] = _TEXT) -> dict[str, Any]:
    return {**prop, "visibleWhen": {"field": "k", "equals": value}}


_HIDING = _group(k=_TEXT, note={**_when("a"), "title": "Note"}, n=_TEXT)
_SENT = {"k": "b", "note": "x", "n": "y"}
_SHOWN = {"k": "b", "n": "y"}


@pytest.mark.parametrize(
    ("prop", "sent", "shown"),
    [
        (_HIDING, _SENT, _SHOWN),
        ({"$ref": "#/$defs/G"}, _SENT, _SHOWN),
        ({"allOf": [_HIDING]}, _SENT, _SHOWN),
        ({"anyOf": [_HIDING, {"type": "null"}]}, _SENT, _SHOWN),
        ({"type": "array", "items": _HIDING}, [_SENT, {"k": "a", "note": "x"}], [_SHOWN, {"k": "a", "note": "x"}]),
        ({"type": "array", "prefixItems": [_TEXT, _HIDING]}, ["a", _SENT], ["a", _SHOWN]),
        ({"type": "object", "additionalProperties": _HIDING}, {"x": _SENT}, {"x": _SHOWN}),
        ({"type": "object", "patternProperties": {"^x": _HIDING}}, {"x": _SENT}, {"x": _SHOWN}),
        (_group(h=_HIDING), {"h": _SENT}, {"h": _SHOWN}),
    ],
)
def test_a_hidden_field_leaves_the_values_and_the_text(prop: dict[str, Any], sent: Any, shown: Any) -> None:
    schema = {**_group(g=prop), "$defs": {"G": _HIDING}}
    assert shown_values(schema, {"g": sent, "more": 1}) == {"g": shown, "more": 1}
    entry = entered_form({"g": sent}, schema, None)
    assert entry.form == {"g": shown}
    assert entry.text == entered_form({"g": shown}, schema, None).text


def test_a_field_leaves_its_group_with_the_field_its_condition_names() -> None:
    later = {**_TEXT, "visibleWhen": {"field": "note", "equals": "x"}}
    schema = _group(g=_group(k=_TEXT, note=_when("a"), later=later))
    assert shown_values(schema, {"g": {"k": "b", "note": "x", "later": "z"}}) == {"g": {"k": "b"}}
    kept = {"g": {"k": "a", "note": "x", "later": "z"}}
    assert shown_values(schema, kept) == kept


_JOINED = [
    _group(m=_TEXT, k={**_TEXT, "visibleWhen": {"field": "m", "equals": "a"}}),
    _group(later=_when("x")),
]


@pytest.mark.parametrize("parts", [_JOINED, _JOINED[::-1], [{"allOf": _JOINED}]])
def test_a_group_joined_of_parts_hides_a_field_with_its_controller_in_another_part(parts: list[Any]) -> None:
    joined = {"type": "object", "allOf": parts}
    hidden = {"m": "b", "k": "x", "later": "z"}
    kept = {**hidden, "m": "a"}
    assert shown_values(joined, hidden) == {"m": "b"}
    assert shown_values(joined, kept) == kept
    for prop in (joined, {"$ref": "#/$defs/G"}, {"anyOf": [joined, {"type": "null"}]}):
        schema = {**_group(g=prop), "$defs": {"G": joined}}
        assert shown_values(schema, {"g": hidden}) == {"g": {"m": "b"}}
        assert shown_values(schema, {"g": kept}) == {"g": kept}
    assert shown_values(_group(g={"type": "array", "items": joined}), {"g": [kept, hidden]}) == {
        "g": [kept, {"m": "b"}]
    }


def test_the_shape_a_value_has_says_what_it_hides() -> None:
    hiding = {**_HIDING, "required": ["k", "note"]}
    asking = {**_group(k=_TEXT, note=_TEXT, more=_TEXT), "required": ["k", "note", "more"]}
    schema = _group(g={"oneOf": [hiding, asking]})
    assert shown_values(schema, {"g": {"k": "b"}}) == {"g": {"k": "b"}}
    assert shown_values(schema, {"g": {"k": "b", "note": "x", "more": "z"}}) == {
        "g": {"k": "b", "note": "x", "more": "z"}
    }


def test_a_shape_that_lacks_only_what_its_joined_group_hides_is_one_the_value_may_have() -> None:
    asking = _group(g={**_group(note=_TEXT), "required": ["later"]})
    other = _group(g=_group(note={**_TEXT, "visibleWhen": {"field": "m", "equals": "a"}}))
    schema = {**_group(g={"type": "object", "allOf": _JOINED}), "anyOf": [asking, other]}
    assert shown_values(schema, {"g": {"m": "b", "k": "x", "note": "n"}}) == {"g": {"m": "b", "note": "n"}}


def test_a_joined_group_a_choice_inside_a_choice_holds_is_judged_whole() -> None:
    joined = {"type": "object", "allOf": [_JOINED[0], {**_JOINED[1], "required": ["later"]}]}
    beside = {"type": "object", "allOf": _JOINED, "required": ["later"]}
    other = {**_group(q=_TEXT), "required": ["q"]}
    for group in (joined, beside):
        schema = _group(g={"anyOf": [{"anyOf": [group, {"type": "null"}]}, other]})
        assert shown_values(schema, {"g": {"m": "b", "k": "x"}}) == {"g": {"m": "b"}}


def test_values_of_a_form_that_hides_nothing_stand() -> None:
    values = {"g": {"k": "b"}}
    assert shown_values(_group(g=_group(k=_TEXT)), values) == values
    assert shown_values(None, values) == values


def test_a_field_is_labelled_by_its_own_title() -> None:
    rows = {"type": "array", "items": _HIDING, "title": "Rows"}
    fields = FormValues(_group(g={**_group(rows=rows), "title": "G"}), lambda node: "title" in node)
    values = {"g": {"rows": [{"k": "a", "note": "x"}]}}
    assert fields.label(values, ("g",)) == "G"
    assert fields.label(values, ("g", "rows", 0)) == "Rows"
    assert fields.label(values, ("g", "rows", 0, "note")) == "Note"
    assert fields.label(values, ("g", "rows", 0, "k")) is None
    assert fields.label(values, ("gone",)) is None


def test_a_field_is_labelled_as_the_shape_its_value_has_titles_it() -> None:
    def shape(kind: str, title: str) -> dict[str, Any]:
        return _group(kind={"const": kind}, d={**_TEXT, "title": title})

    fields = FormValues(_group(g={"oneOf": [shape("a", "Start"), shape("b", "End")]}), lambda n: "title" in n)
    assert fields.label({"g": {"kind": "a", "d": "x"}}, ("g", "d")) == "Start"
    assert fields.label({"g": {"kind": "b", "d": "x"}}, ("g", "d")) == "End"
    assert fields.label({"g": {"d": "x"}}, ("g", "d")) is None


def test_two_choices_of_a_group_hide_a_field_together() -> None:
    either = [_group(a=_TEXT, more=_when("a")), _group(b=_TEXT, more=_when("a"))]
    schema = _group(
        g={**_group(k=_TEXT), "allOf": [{"anyOf": either}, {"anyOf": [_group(n=_when("a")), _group(m=_TEXT)]}]}
    )
    assert shown_values(schema, {"g": {"k": "b", "more": "x", "n": "y"}}) == {"g": {"k": "b", "n": "y"}}


def test_a_shape_that_lacks_only_what_its_group_hides_is_one_the_value_may_have() -> None:
    # The first shape demands ``more`` in ``g``, which a condition stated beside the choice hides.
    asking = _group(g={**_group(note=_TEXT), "required": ["more"]})
    schema = {**_group(g=_group(k=_TEXT, more=_when("a"))), "anyOf": [asking, _group(g=_group(note=_when("a")))]}
    assert shown_values(schema, {"g": {"k": "b", "note": "x"}}) == {"g": {"k": "b", "note": "x"}}
    # Where it is shown and not given, the shape is none of the value's.
    lacking = {**schema, "anyOf": [asking, _group(g=_group(note=_when("b")))]}
    assert shown_values(lacking, {"g": {"k": "a", "note": "x"}}) == {"g": {"k": "a"}}
