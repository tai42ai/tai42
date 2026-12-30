"""What an act lays on a view record: whose value stands, which field is drawn anew, which line stays."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from tai42_channel_slack.correlation import QuestionRecord, ViewLine, ViewRecord
from tai42_channel_slack.form_blocks import FIELD_ACTION_ID
from tai42_channel_slack.forms import start_view
from tai42_channel_slack.view_update import (
    answer_of,
    failed_line,
    field_line,
    laid,
    refusal_line,
    with_entries,
    with_lines,
    with_update,
)

from .conftest import TEST_WORKSPACE_ID
from .form_modal import make_question

_PROPERTIES: dict[str, Any] = {
    "note": {"type": "string"},
    "plan": {"type": "string", "enum": ["a", "b"]},
    "extras": {"type": "array", "items": {"type": "string", "enum": ["x", "y"]}},
    "when": {"type": "string", "format": "date-time"},
    "a/b": {"type": "string"},
}
_LISTS = {"plan": [{"value": "a"}, {"value": "b"}], "extras": [{"value": "x"}, {"value": "y"}]}
_REACTIONS = {"field_changed": ["note"], "submitted": True, "choices": ["plan", "extras"]}


def _question(**parts: Any) -> QuestionRecord:
    return make_question(_PROPERTIES, **{"options": _LISTS, "reactions": _REACTIONS, **parts})


def _view(question: QuestionRecord, **parts: Any) -> ViewRecord:
    start = start_view(question, view_id="V1", workspace_id=TEST_WORKSPACE_ID, time_zone=None)
    return replace(start, **parts)


def _text(value: str | None) -> dict[str, Any]:
    return {FIELD_ACTION_ID: {"type": "plain_text_input", "value": value}}


def _pick(*values: str) -> dict[str, Any]:
    return {FIELD_ACTION_ID: {"type": "static_select", "selected_option": {"value": values[0]}}}


def _picks(*values: str) -> dict[str, Any]:
    return {FIELD_ACTION_ID: {"type": "checkboxes", "selected_options": [{"value": value} for value in values]}}


# -- the entries ----------------------------------------------------------------


def test_an_entry_is_taken_as_made_and_leaves_the_count():
    question = _question()
    taken = with_entries(question, _view(question), {"note/0": _text("hello"), "a/b/0": _text("x")}, paints=0)

    assert taken.whole
    assert taken.view.values == {"note": "hello", "a/b": "x"}
    assert set(taken.view.counts.values()) == {0}


def test_an_emptied_field_is_unfilled():
    question = _question()
    view = _view(question, values={"note": "hello", "extras": ["x"]})

    taken = with_entries(question, view, {"note/0": _text(None), "extras/0": _picks()}, paints=0)

    assert taken.whole
    assert taken.view.values == {}


def test_an_entry_of_a_block_since_replaced_is_dropped():
    question = _question()
    view = _view(question, values={"note": "the form's"}, counts={**dict.fromkeys(_PROPERTIES, 0), "note": 1})

    taken = with_entries(question, view, {"note/0": _text("typed before")}, paints=0)

    assert not taken.whole
    assert taken.view.values == {"note": "the form's"}
    assert taken.view.counts["note"] == 1


def test_a_pick_the_list_does_not_offer_is_unfilled_and_drawn_anew():
    question = _question()
    view = _view(question, options={**_LISTS, "plan": [{"value": "b"}], "extras": [{"value": "y"}]})

    taken = with_entries(question, view, {"plan/0": _pick("a"), "extras/0": _picks("x", "y")}, paints=0)

    assert not taken.whole
    assert taken.view.values == {"extras": ["y"]}
    assert (taken.view.counts["plan"], taken.view.counts["extras"]) == (1, 1)


# -- the form's update ----------------------------------------------------------


@pytest.mark.parametrize(
    ("held", "update", "values", "count"),
    [
        ({}, {"values": {"note": "set"}}, {"note": "set"}, 1),
        ({"note": "typed"}, {"values": {"note": "set"}}, {"note": "set"}, 1),
        ({"note": "typed"}, {"values": {"note": None}}, {}, 1),
        ({"note": "typed"}, {"values": {"note": "typed"}}, {"note": "typed"}, 0),
        ({}, {"values": {"note": None}}, {}, 0),
        ({"note": "typed"}, {"errors": {"note": "no"}}, {"note": "typed"}, 0),
        ({"note": "typed"}, {"display": {"total": 3}}, {"note": "typed"}, 0),
    ],
    ids=["over nothing", "over an entry", "cleared", "the same", "null on empty", "an error", "a slot"],
)
def test_a_value_the_form_makes_another_is_drawn_anew(held, update, values, count):
    question = _question()

    after = with_update(question, _view(question, values=held), update)

    assert after.values == values
    assert after.counts["note"] == count


@pytest.mark.parametrize(
    ("held", "update", "values", "count"),
    [
        ("a", {"options": {"plan": [{"value": "a"}]}}, {"plan": "a"}, 0),
        (None, {"options": {"plan": [{"value": "c"}]}}, {}, 0),
        ("a", {"options": {"plan": [{"value": "c"}]}}, {}, 1),
        ("a", {"options": {"plan": [{"value": "c"}]}, "values": {"plan": "c"}}, {"plan": "c"}, 1),
        ("a", {"options": {"plan": [{"value": "c"}]}, "values": {"plan": "a"}}, {"plan": "a"}, 0),
    ],
    ids=["offers the pick", "over no pick", "lacks the pick", "with a value", "with a value it lacks"],
)
def test_a_new_list_keeps_the_pick_it_offers_before_the_values_are_set(held, update, values, count):
    question = _question()
    view = _view(question, values={} if held is None else {"plan": held})

    after = with_update(question, view, update)

    assert after.values == values
    assert after.counts["plan"] == count
    assert after.options == {**_LISTS, "plan": update["options"]["plan"]}


def test_a_multiple_choice_keeps_the_picks_a_new_list_offers():
    question = _question()
    view = _view(question, values={"extras": ["x", "y"]})

    after = with_update(question, view, {"options": {"extras": [{"value": "y"}, {"value": "z"}]}})

    assert after.values == {"extras": ["y"]}
    assert after.counts["extras"] == 1


def test_a_value_set_twice_is_drawn_anew_twice():
    question = _question()
    once = with_update(question, _view(question), {"values": {"note": "one"}})

    assert with_update(question, once, {"values": {"note": "two"}}).counts["note"] == 2


def test_the_same_moment_written_in_another_zone_is_the_same_value():
    question = _question()
    view = _view(question, values={"when": "2026-05-01T12:00:00+03:00"})

    after = with_update(question, view, {"values": {"when": "2026-05-01T09:00:00+00:00"}})

    assert after.values == {"when": "2026-05-01T12:00:00+03:00"}
    assert after.counts["when"] == 0


def test_a_blank_label_or_second_line_of_a_choice_is_none():
    question = _question()
    given = [{"value": "a", "label": "", "description": "  "}, {"value": "b", "label": "B", "description": "two"}]

    after = with_update(question, _view(question), {"options": {"plan": given}})

    assert after.options["plan"] == [{"value": "a"}, {"value": "b", "label": "B", "description": "two"}]


def test_a_slot_keeps_its_text_beside_a_later_one():
    question = _question()
    once = with_update(question, _view(question), {"display": {"total": "3"}})

    assert with_update(question, once, {"display": {"note": "n"}}).display == {"total": "3", "note": "n"}


# -- the answer -----------------------------------------------------------------


def test_the_answer_leaves_out_what_the_values_hide():
    question = make_question(
        {
            "kind": {"type": "string"},
            "detail": {"type": "string", "visibleWhen": {"field": "kind", "equals": "other"}},
            "more": {"type": "string", "visibleWhen": {"field": "detail", "equals": "d"}},
        }
    )
    view = _view(question, values={"kind": "main", "detail": "d", "more": "m"})

    assert answer_of(question, view) == {"kind": "main"}


def test_an_update_laid_on_an_answer_drops_then_sets():
    update = {"options": {"plan": [{"value": "b"}]}, "values": {"note": None, "code": 7}}

    assert laid({"plan": "a", "note": "n", "other": "o"}, update) == {"other": "o", "code": 7}


# -- the lines ------------------------------------------------------------------


def _painted(line: ViewLine, paint: int) -> ViewLine:
    return replace(line, painted=paint)


def test_a_line_leaves_at_the_first_act_that_arrived_after_its_paint():
    question = _question()
    view = _view(question, lines=(_painted(field_line("note", "wrong"), 3),))

    assert with_entries(question, view, {}, paints=2).view.lines == view.lines
    assert with_entries(question, view, {}, paints=3).view.lines == ()


def test_a_line_not_painted_yet_stays():
    question = _question()
    view = _view(question, lines=(field_line("note", "wrong"),))

    assert with_entries(question, view, {}, paints=9).view.lines == view.lines


def test_a_line_leaves_when_its_value_becomes_another():
    question = _question()
    lines = (_painted(field_line("note", "wrong"), 3), _painted(failed_line(question, about="plan"), 3))
    view = _view(question, values={"note": "n"}, lines=lines)

    assert with_entries(question, view, {"note/0": _text("m")}, paints=2).view.lines == lines[1:]
    assert with_update(question, view, {"values": {"plan": "a"}}).lines == lines[:1]


def test_a_newer_line_takes_an_older_ones_place():
    question = _question()
    view = _view(question, lines=(field_line("note", "old"), field_line("plan", "stays")))

    after = with_lines(view, [field_line("note", "new")])

    assert [line.text for line in after.lines] == ["stays", "new"]


def test_a_refusal_that_names_no_field_shown_stands_under_the_first():
    question = _question()
    view = _view(question)

    assert refusal_line(question, view, "plan", "no").field == "plan"
    assert refusal_line(question, view, None, "no").field == "note"
    assert refusal_line(question, view, "gone", "no").field == "note"


def test_the_failed_line_is_the_callers_with_the_reason_in_it():
    assert failed_line(_question()).text.startswith("Sorry, this form could not be updated")
    question = _question(wording={"form": {"update_failed": "Not now: {reason}"}})
    assert failed_line(question, reason="closed").text == "Not now: closed"
