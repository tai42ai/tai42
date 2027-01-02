"""A change in an open form and its Back button: acknowledged first, then one at a time, each paint the whole truth."""

from __future__ import annotations

import asyncio
import logging
import traceback
from collections.abc import AsyncIterator, Mapping
from typing import Any
from unittest.mock import AsyncMock

import pytest
from tai42_contract.interactions import (
    FieldChangedEvent,
    FormReactionError,
    FormReactionHandlerError,
    FormReactionRequestError,
)

from tai42_channel_slack.client import SlackCallError
from tai42_channel_slack.correlation import QuestionRecord, get_view, mark_waiting, release_question
from tai42_channel_slack.inbound.form_acts import back_pressed, field_changed
from tai42_channel_slack.view_lock import ViewTurnLostError, arrive, held

from .conftest import make_bot
from .form_modal import (
    INTERACTION_ID,
    OpenModal,
    SlackViews,
    change,
    held_view,
    make_question,
    post_question,
    press_back,
    press_submit,
    slack_views,
    work,
)

pytestmark = pytest.mark.usefixtures("slack_env", "fake_redis")

_FAILED = "Sorry, this form could not be updated right now. Please try again."
_REACTIONS = {"field_changed": ["code"]}
_LISTING = {**_REACTIONS, "submitted": True, "choices": ["plan"]}
_PROPERTIES: dict[str, Any] = {
    "code": {"type": "string"},
    "note": {"type": "string"},
    "plan": {"type": "string", "control": "dropdown"},
}
_LISTS = {"plan": [{"value": "a"}, {"value": "b"}]}


@pytest.fixture
async def slack(stub_app) -> AsyncIterator[SlackViews]:
    async with slack_views(stub_app) as views:
        yield views


async def _opened(slack: SlackViews, **parts: Any) -> OpenModal:
    question = make_question(_PROPERTIES, **{"options": _LISTS, "reactions": _REACTIONS, **parts})
    await post_question(question)
    return await OpenModal.open(slack, question)


class _Reaction:
    """The form's handler: each call waits until the test lets it go, then answers with what the test gives."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._answers: asyncio.Queue[dict[str, Any] | Exception] = asyncio.Queue()
        self._called = asyncio.Event()

    async def __call__(self, interaction_id: str, event: Any, partial_values: Mapping[str, Any]) -> dict[str, Any]:
        self.calls.append(dict(partial_values))
        self._called.set()
        answer = await self._answers.get()
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def called(self) -> None:
        await asyncio.wait_for(self._called.wait(), 10)
        self._called.clear()

    def let_go(self, answer: dict[str, Any] | Exception) -> None:
        self._answers.put_nowait(answer)


@pytest.fixture
def reaction(interactions, monkeypatch) -> _Reaction:
    handler = _Reaction()
    monkeypatch.setattr(interactions, "react", handler)
    return handler


async def _begin(modal: OpenModal, name: str, value: Any) -> asyncio.Task[None]:
    """Enter a value and leave the change's work running."""
    modal.enter(name, value)
    response = await field_changed(make_bot(), modal.change(name))
    return asyncio.create_task(work(response))


# -- the acknowledgement and the reaction -----------------------------------------


async def test_a_change_is_acknowledged_before_its_work(slack, interactions):
    modal = await _opened(slack)
    modal.enter("code", "7")

    response = await field_changed(make_bot(), modal.change("code"))

    assert response.status_code == 200
    assert (interactions.react_calls, slack.painted) == ([], [])
    await work(response)
    assert [call.event for call in interactions.react_calls] == [FieldChangedEvent(field="code")]
    assert len(slack.painted) == 1


async def test_a_reaction_is_given_the_entries_so_far_and_its_update_is_drawn(slack, interactions):
    modal = await _opened(
        slack,
        reactions=_LISTING,
        display={},
        pages=[
            {
                "title": "One",
                "elements": [
                    {"kind": "field", "name": "code"},
                    {"kind": "body", "slot": "total"},
                    {"kind": "field", "name": "note"},
                    {"kind": "field", "name": "plan"},
                ],
            }
        ],
    )
    modal.enter("note", "mine")
    interactions.react_result = {
        "values": {"plan": "c"},
        "options": {"plan": [{"value": "c"}]},
        "display": {"total": 3},
    }

    await change(modal, "code", "7")

    assert interactions.react_calls[0].partial_values == {"code": "7", "note": "mine"}
    assert (modal.entry("code"), modal.entry("note"), modal.entry("plan")) == ("7", "mine", "c")
    assert "3" in modal.texts
    interactions.react_result = {}
    await change(modal, "code", "8")
    assert "3" in modal.texts


async def test_a_field_without_a_reaction_calls_no_handler(slack, interactions):
    modal = await _opened(slack, reactions=None)

    await change(modal, "code", "7")

    assert interactions.react_calls == []
    assert (await held_view(modal)).values == {"code": "7"}


async def test_a_hidden_fields_entry_reaches_no_reaction_and_shows_again_as_it_was(slack, interactions):
    properties = {
        "kind": {"type": "string"},
        "detail": {"type": "string", "visibleWhen": {"field": "kind", "equals": "other"}},
    }
    question = make_question(properties, reactions={"field_changed": ["kind"]}, values={"detail": "prefilled"})
    await post_question(question)
    modal = await OpenModal.open(slack, question)
    assert modal.fields == ["kind/0"]

    await change(modal, "kind", "main")
    assert interactions.react_calls[0].partial_values == {"kind": "main"}
    assert modal.fields == ["kind/0"]

    await change(modal, "kind", "other")
    assert interactions.react_calls[1].partial_values == {"kind": "other", "detail": "prefilled"}
    assert (modal.fields, modal.entry("detail")) == (["kind/0", "detail/0"], "prefilled")


# -- a value the form sets ----------------------------------------------------------


async def test_a_value_the_form_sets_or_clears_shows_over_what_was_typed(slack, interactions):
    modal = await _opened(slack)
    modal.enter("note", "typed")
    interactions.react_result = {"values": {"note": "set"}}
    await change(modal, "code", "7")
    assert (modal.fields[1], modal.entry("note")) == ("note/1", "set")

    interactions.react_result = {"values": {"note": None}}
    await change(modal, "code", "8")
    assert (modal.fields[1], modal.entry("note")) == ("note/2", None)
    assert (await held_view(modal)).values == {"code": "8"}


async def test_what_is_typed_while_a_reaction_runs_stands(slack, reaction):
    modal = await _opened(slack, values={"note": "asked"})
    running = await _begin(modal, "code", "7")
    await reaction.called()
    modal.enter("note", "typed meanwhile")

    reaction.let_go({"values": {"note": "asked"}})
    await running

    assert (modal.fields[1], modal.entry("note")) == ("note/0", "typed meanwhile")


async def test_a_pick_made_while_a_new_list_was_made_stands_where_the_list_offers_it(slack, reaction):
    modal = await _opened(slack, reactions=_LISTING)
    running = await _begin(modal, "code", "7")
    await reaction.called()
    modal.enter("plan", "b")
    reaction.let_go({"options": {"plan": [{"value": "b"}, {"value": "c"}]}})
    await running
    assert (modal.fields[2], modal.entry("plan")) == ("plan/0", "b")

    second = await _begin(modal, "code", "8")
    reaction.let_go({})
    await second
    assert (await held_view(modal)).values == {"code": "8", "plan": "b"}


async def test_a_pick_made_while_a_new_list_was_made_goes_where_the_list_lacks_it(slack, reaction):
    modal = await _opened(slack, reactions=_LISTING)
    running = await _begin(modal, "code", "7")
    await reaction.called()
    modal.enter("plan", "a")
    reaction.let_go({"options": {"plan": [{"value": "c"}]}})
    await running

    # The record held no pick, so the block stood; the next payload carries the pick, and it is unfilled there.
    second = await _begin(modal, "code", "8")
    await reaction.called()
    assert reaction.calls[-1] == {"code": "8"}
    reaction.let_go({})
    await second
    assert (modal.fields[2], modal.entry("plan")) == ("plan/1", None)


# -- one act at a time ---------------------------------------------------------------


async def test_after_two_quick_changes_the_view_shows_the_result_of_both(slack, reaction):
    modal = await _opened(slack, reactions={"field_changed": ["code", "note"]})
    first = await _begin(modal, "code", "7")
    await reaction.called()
    second = await _begin(modal, "note", "n")
    await asyncio.sleep(0.3)
    assert len(reaction.calls) == 1

    reaction.let_go({"values": {"plan": "a"}, "errors": {"code": "too short"}})
    await first
    reaction.let_go({})
    await second

    assert reaction.calls == [{"code": "7"}, {"code": "7", "note": "n", "plan": "a"}]
    assert (modal.entry("code"), modal.entry("note"), modal.entry("plan")) == ("7", "n", "a")
    # The second act was waiting when the line was painted, so nobody has read it yet.
    assert "too short" in modal.under("code")[0]
    reaction.let_go({})
    await change(modal, "note", "m")
    assert modal.under("code") == []


async def test_a_line_leaves_when_the_value_it_is_about_becomes_another(slack, reaction):
    modal = await _opened(slack)
    first = await _begin(modal, "code", "7")
    await reaction.called()
    second = await _begin(modal, "code", "8")
    reaction.let_go({"errors": {"code": "too short"}})
    await first
    assert "too short" in modal.under("code")[0]

    reaction.let_go({})
    await second

    assert modal.under("code") == []


async def test_two_people_who_open_one_form_never_see_each_others_entries(slack, interactions):
    modal = await _opened(slack)
    question = make_question(_PROPERTIES, options=_LISTS, reactions=_REACTIONS)
    other = await OpenModal.open(slack, question, view_id="V2")

    await change(modal, "code", "mine")
    await change(other, "code", "theirs")

    assert interactions.react_calls[1].partial_values == {"code": "theirs"}
    assert (modal.entry("code"), other.entry("code")) == ("mine", "theirs")


async def test_a_changes_redraw_after_a_submit_draws_the_submits_stage(slack, reaction):
    modal = await _opened(slack)
    running = await _begin(modal, "code", "7")
    await reaction.called()
    submitted = await press_submit(modal)
    assert "Sending your answer…" in modal.texts

    reaction.let_go({})
    await running

    assert "Sending your answer…" in modal.texts
    assert (await held_view(modal)).stage == "waiting"
    assert submitted.background is not None


async def test_a_submit_that_comes_during_a_changes_paint_keeps_its_stage(slack, interactions):
    modal = await _opened(slack)
    slack.meanwhile = lambda: mark_waiting(modal.view_id)

    await change(modal, "code", "7")

    assert (await held_view(modal)).stage == "waiting"


async def test_an_act_whose_turn_lapsed_does_not_run_and_says_so(slack, interactions, fake_redis):
    modal = await _opened(slack)
    modal.enter("code", "7")
    response = await field_changed(make_bot(), modal.change("code"))
    del fake_redis.store["channel:slack:view-leases:V1"]

    with pytest.raises(ViewTurnLostError):
        await work(response)

    assert (interactions.react_calls, slack.painted) == ([], [])


# -- a change that fails ---------------------------------------------------------------


@pytest.mark.parametrize(
    "raised", [RuntimeError("boom"), FormReactionError("the handler is away")], ids=["any failure", "a reason"]
)
async def test_a_reaction_that_fails_is_told_over_the_form(slack, interactions, caplog, raised):
    modal = await _opened(slack)
    interactions.react_error = raised

    with caplog.at_level(logging.ERROR):
        await change(modal, "code", "7")

    assert any(_FAILED in text for text in modal.texts)
    assert modal.entry("code") == "7"
    assert "the reaction of form int-77 to field 'code' failed" in caplog.text


def _refusal() -> FormReactionRequestError:
    refusal = FormReactionRequestError("reaction values do not fit: 'typed-by-a-person' is not of type 'integer'")
    refusal.__cause__ = ValueError("typed-by-a-person")
    return refusal


async def test_the_log_of_a_refused_change_names_the_field_and_the_kind_and_not_the_value(slack, interactions, caplog):
    modal = await _opened(slack)
    interactions.react_error = _refusal()

    with caplog.at_level(logging.DEBUG):
        await change(modal, "code", "7")

    assert "the reaction of form int-77 to field 'code' failed: FormReactionRequestError" in caplog.text
    assert "typed-by-a-person" not in caplog.text


async def test_a_failed_read_of_the_line_does_not_carry_the_refused_change(
    slack, interactions, stub_app, monkeypatch: pytest.MonkeyPatch
):
    modal = await _opened(slack)
    interactions.react_error = _refusal()
    monkeypatch.setattr(stub_app.conversations, "reply_texts", AsyncMock(side_effect=RuntimeError("no store")))

    with pytest.raises(RuntimeError, match="no store") as failed:
        await change(modal, "code", "7")

    assert "typed-by-a-person" not in "".join(traceback.format_exception(failed.value))


async def test_a_reaction_s_handler_failure_is_told_and_left_to_the_platform_s_log(slack, interactions, caplog):
    modal = await _opened(slack)
    interactions.react_error = FormReactionHandlerError("'typed-by-a-person' is not of type 'integer'")

    await change(modal, "code", "7")

    assert any(_FAILED in text for text in modal.texts)
    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


@pytest.mark.parametrize(
    "update",
    [
        {"values": {"note": "set", "plan": "z"}},
        {"values": {"note": "set"}, "options": {"plan": [{"value": "v" * 200}]}},
    ],
    ids=["a value its list lacks", "a list past Slack's cap"],
)
async def test_an_update_slack_cannot_draw_leaves_the_record_as_it_was(slack, interactions, caplog, update):
    modal = await _opened(slack, reactions=_LISTING)
    interactions.react_result = update

    with caplog.at_level(logging.ERROR):
        await change(modal, "code", "7")

    record = await held_view(modal)
    assert (record.values, record.options) == ({"code": "7"}, _LISTS)
    assert set(record.counts.values()) == {0}
    assert any(_FAILED in text for text in modal.texts)
    assert "was given an update it cannot draw" in caplog.text


_GIVEN = "typed-by-a-person"
_LIST = [{"value": "a"}, {"value": "b"}]


@pytest.mark.parametrize(
    ("prop", "update", "given", "rule"),
    [
        ({}, {"options": {"due": [{"value": "a", "label": _GIVEN * 5}]}}, _GIVEN, "option exceeds 75"),
        (
            {},
            {"options": {"due": [{"value": "a", "label": _GIVEN, "description": "d" * 76}]}},
            _GIVEN,
            "option description exceeds 75",
        ),
        ({}, {"options": {"due": _LIST}, "values": {"due": _GIVEN}}, _GIVEN, "not among its options"),
        (
            {"type": "array", "items": {"type": "string"}},
            {"options": {"due": _LIST}, "values": {"due": _GIVEN}},
            _GIVEN,
            "must be a list",
        ),
        ({"format": "date"}, {"values": {"due": _GIVEN}}, _GIVEN, "must be 'YYYY-MM-DD'"),
        ({"format": "date"}, {"values": {"due": "2031-02-30"}}, "2031", "not a valid calendar date"),
        ({"format": "time"}, {"values": {"due": _GIVEN}}, _GIVEN, "must be 'HH:mm'"),
        ({"format": "time"}, {"values": {"due": "27:43"}}, "27:43", "not a valid time of day"),
        ({"format": "date-time"}, {"values": {"due": _GIVEN}}, _GIVEN, "date and time with its offset"),
        ({"format": "date-time"}, {"values": {"due": "2031-02-03T04:05"}}, "2031", "date and time with its offset"),
    ],
    ids=[
        "an option's name",
        "an option's second line",
        "a pick",
        "a pick that is no list",
        "a date's shape",
        "a date",
        "a time's shape",
        "a time",
        "a moment",
        "a moment without an offset",
    ],
)
async def test_the_log_of_an_update_names_the_field_and_the_rule_and_not_the_value(
    slack, interactions, caplog, prop, update, given, rule
):
    properties = {"code": {"type": "string"}, "due": {"type": "string", **prop}}
    modal = await _opened(slack, schema={"type": "object", "properties": properties}, options={})
    interactions.react_result = update

    with caplog.at_level(logging.ERROR):
        await change(modal, "code", "7")

    assert "'due'" in caplog.text
    assert rule in caplog.text
    assert given not in caplog.text


async def test_an_update_the_review_page_cannot_draw_is_refused_with_the_fields_on_screen(slack, interactions):
    pages = [
        {"title": "One", "elements": [{"kind": "field", "name": "code"}]},
        {"title": "Check", "kind": "review", "elements": [{"kind": "image", "slot": "picture", "alt": ""}]},
    ]
    question = make_question({"code": {"type": "string"}}, pages=pages, reactions=_REACTIONS)
    await post_question(question)
    modal = await OpenModal.open(slack, question)
    interactions.react_result = {"display": {"picture": "data:image/png;base64,AAAA"}}

    await change(modal, "code", "7")

    assert (await held_view(modal)).display == {}
    assert any(_FAILED in text for text in modal.texts)


async def test_a_failed_paint_keeps_the_entries_and_none_of_the_update(slack, interactions):
    modal = await _opened(slack)
    interactions.react_result = {"values": {"note": "set"}, "errors": {"code": "no"}}
    slack.refusal = "fatal_error"

    with pytest.raises(SlackCallError, match="fatal_error"):
        await change(modal, "code", "7")

    record = await held_view(modal)
    assert (record.values, record.counts["note"], record.lines, record.paints) == ({"code": "7"}, 0, (), 0)
    slack.refusal = None
    interactions.react_result = {}
    await change(modal, "code", "8")
    assert modal.entry("code") == "8"


async def test_a_block_a_failed_paint_left_on_screen_is_still_read(slack, reaction):
    modal = await _opened(slack, reactions=_LISTING)
    running = await _begin(modal, "code", "7")
    await reaction.called()
    modal.enter("plan", "a")
    reaction.let_go({"options": {"plan": [{"value": "c"}]}})
    await running
    # The unoffered pick is cleared, but the paint that would draw its field anew fails.
    slack.refusal = "fatal_error"
    reaction.let_go({})
    with pytest.raises(SlackCallError):
        await change(modal, "code", "8")
    slack.refusal = None
    modal.enter("plan", "c")

    reaction.let_go({})
    await change(modal, "code", "9")

    assert (await held_view(modal)).values == {"code": "9", "plan": "c"}


# -- a question that is over ------------------------------------------------------------


@pytest.mark.parametrize("act", ["change", "back"])
async def test_an_act_on_a_question_that_is_over_draws_so(slack, interactions, act):
    pages = [
        {"title": "One", "elements": [{"kind": "field", "name": "code"}]},
        {"title": "Check", "kind": "review", "elements": []},
    ]
    question = make_question({"code": {"type": "string"}}, pages=pages, reactions=_REACTIONS)
    await post_question(question)
    modal = await OpenModal.open(slack, question)
    if act == "back":
        await press_submit(modal)
    await release_question(INTERACTION_ID)

    await (press_back(modal) if act == "back" else change(modal, "code", "7"))

    assert interactions.react_calls == []
    assert modal.fields == []
    assert modal.texts == ["This question is no longer available."]


async def test_a_question_that_ends_while_its_reaction_runs_draws_so(slack, reaction):
    modal = await _opened(slack)
    running = await _begin(modal, "code", "7")
    await reaction.called()
    await release_question(INTERACTION_ID)

    reaction.let_go({"values": {"note": "set"}})
    await running

    assert modal.texts == ["This question is no longer available."]
    assert await get_view(modal.view_id) is None


async def test_a_question_that_ends_during_the_paint_draws_so(slack, interactions):
    modal = await _opened(slack)
    slack.meanwhile = lambda: release_question(INTERACTION_ID)

    await change(modal, "code", "7")

    assert modal.texts == ["This question is no longer available."]


# -- the Back button ---------------------------------------------------------------------


def _reviewed(**parts: Any) -> QuestionRecord:
    pages = [
        {"title": "One", "elements": [{"kind": "field", "name": "code"}, {"kind": "field", "name": "note"}]},
        {"title": "Check", "kind": "review", "elements": []},
    ]
    properties = {"code": {"type": "string"}, "note": {"type": "string"}}
    return make_question(properties, **{"pages": pages, **parts})


async def test_the_back_button_draws_the_fields_again_with_every_entry(slack):
    question = _reviewed()
    await post_question(question)
    modal = await OpenModal.open(slack, question)
    modal.enter("code", "7")
    modal.enter("note", "mine")
    await press_submit(modal)
    assert modal.fields == []

    response = await back_pressed(make_bot(), modal.back())
    assert slack.painted == []
    await work(response)

    assert (modal.entry("code"), modal.entry("note")) == ("7", "mine")
    assert (await held_view(modal)).stage == "fields"


async def test_a_back_button_that_ran_as_a_submit_came_keeps_the_submits_view(slack):
    question = _reviewed()
    await post_question(question)
    modal = await OpenModal.open(slack, question)
    await press_submit(modal)
    response = await back_pressed(make_bot(), modal.back())
    await mark_waiting(modal.view_id)

    await work(response)

    assert "Sending your answer…" in modal.texts
    assert (await held_view(modal)).stage == "waiting"


async def test_an_act_waits_for_the_one_that_arrived_before_it(slack, interactions):
    modal = await _opened(slack)
    before = await arrive(modal.view_id)
    running = await _begin(modal, "code", "7")
    await asyncio.sleep(0.3)
    assert interactions.react_calls == []

    async with held(before):
        pass
    await running
    assert len(interactions.react_calls) == 1
