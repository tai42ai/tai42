"""The words of the callback pages, the answer doors and the reaction door: the route's own, else the built-in ones."""

from __future__ import annotations

import html
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    AnswerFormat,
    FormReactionClosedError,
    FormReactionHandlerError,
    InteractionRequest,
    InteractionResponse,
)
from tests._fakes.addressing_channels import NotifyRecordingChannel
from tests._fakes.worded_line import WordedLine, serve_worded_line

from tai42_skeleton.conversations.drawn_replies import DrawnReplies
from tai42_skeleton.interactions import callback_claim, reaction, reaction_failed
from tai42_skeleton.interactions.callback_claim import claim_typed_answer, resolve_claim
from tai42_skeleton.operations.errors import BadRequestError, UpstreamError
from tai42_skeleton.operations.interactions import answer_interaction, react_interaction
from tai42_skeleton.routers import interactions as router
from tai42_skeleton.routers.interactions.form_script import FORM_SUBMIT_SCRIPT

from ..._http_responses import response_error, response_json
from ._harness import make_request

_PERSON = "alice-1"


@pytest.fixture(autouse=True)
def _channel(register_channel) -> None:
    register_channel("fakechan", NotifyRecordingChannel())


async def _asked(wired, answer_format: AnswerFormat, payload: dict[str, Any] | None = None, **fields: Any) -> None:
    """Hold a question asked in the conversation ``alice-1`` has on the line."""
    now = datetime.now(UTC)
    request = InteractionRequest(
        interaction_id="i1",
        group_id="g1",
        question="?",
        answer_format=answer_format,
        format_payload=payload,
        reply_to=wired.store.reply_key("i1"),
        created_at=now,
        timeout_at=now + timedelta(seconds=60),
        channel="fakechan",
        recipient=_PERSON,
        sender_identity="op-1",
        route_name="line-a",
        **fields,
    )
    await wired.store.add(wired.fake, request, idle_ttl=86400, ticket="TKT", ticket_ttl=60)


async def _answered(wired) -> None:
    response = InteractionResponse(interaction_id="i1", answer="x", answered_by="a", answered_at=datetime.now(UTC))
    await wired.store.record_answer(
        wired.fake,
        response,
        "g1",
        reply_ttl=60,
        ticket="TKT",
        ticket_ttl=86400,
        continuation_horizon=60,
        continuation_first_attempt_at_ms=0,
    )


async def _refusal(body: bytes) -> dict[str, Any]:
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=body))
    assert resp.status_code == 400
    return response_json(resp)


async def _page(headers: dict[str, str] | None = None) -> str:
    resp = await router.callback(make_request("GET", path_params={"ticket": "TKT"}, headers=headers))
    assert resp.status_code == 200
    return html.unescape(bytes(resp.body).decode().split("<script>")[0])


_PICK = {"options": ["red", "blue"]}
_NAME_FORM = {
    "schema": {
        "type": "object",
        "properties": {"name": {"type": "string", "minLength": 3}},
        "required": ["name"],
        "additionalProperties": False,
    }
}


@pytest.mark.parametrize(
    ("answer_format", "payload", "body", "code", "built_in", "own", "drawn"),
    [
        (AnswerFormat.TEXT, None, b"1", "answer_not_text", "answer must be a string", "Bitte Text.", "Bitte Text."),
        (
            AnswerFormat.SELECT,
            _PICK,
            b'"green"',
            "answer_not_offered",
            "answer must be one of ['red', 'blue']",
            "Nur {options}",
            "Nur ['red', 'blue']",
        ),
        (
            AnswerFormat.TEXT,
            None,
            b'"a\\u0000b"',
            "answer_unstorable_character",
            "answer holds a character that cannot be stored (U+0000)",
            "Zeichen {character} geht nicht.",
            "Zeichen U+0000 geht nicht.",
        ),
        (AnswerFormat.FORM, _NAME_FORM, b"1", "answer_not_object", "answer must be an object", "Kein Formular.", None),
        (AnswerFormat.FORM, _NAME_FORM, b"{}", "field_required", "This field is required", "Pflichtfeld.", None),
        (
            AnswerFormat.FORM,
            _NAME_FORM,
            b'{"name": "ab"}',
            "field_min_length",
            "Enter at least 3 characters",
            "Mindestens {min} Zeichen",
            "Mindestens 3 Zeichen",
        ),
        (
            AnswerFormat.FORM,
            _NAME_FORM,
            b'{"name": "abc", "x": 1}',
            "answer_schema",
            "answer does not match schema: Additional properties are not allowed ('x' was unexpected)",
            "Schema: {detail}",
            "Schema: answer does not match schema: Additional properties are not allowed ('x' was unexpected)",
        ),
    ],
)
async def test_the_answer_door_refuses_in_the_route_s_words(
    wired, monkeypatch, answer_format, payload, body, code, built_in, own, drawn
):
    await _asked(wired, answer_format, payload)
    sent = b'{"answer": ' + body + b"}"
    serve_worded_line(monkeypatch)
    assert (await _refusal(sent))["error"] == built_in
    line = serve_worded_line(monkeypatch, **{code: {"de": own, "fr": "Non."}})
    assert (await _refusal(sent))["error"] == (drawn or own)
    line.speaks(_PERSON, "fr")
    assert (await _refusal(sent))["error"] == "Non."


async def test_a_question_asked_to_a_channel_s_default_line_is_refused_in_that_line_s_words(wired, monkeypatch):
    now = datetime.now(UTC)
    request = InteractionRequest(
        interaction_id="i1",
        group_id="g1",
        question="?",
        answer_format=AnswerFormat.CONFIRM,
        reply_to=wired.store.reply_key("i1"),
        created_at=now,
        timeout_at=now + timedelta(seconds=60),
        channel="fakechan",
        recipient=_PERSON,
    )
    await wired.store.add(wired.fake, request, idle_ttl=86400, ticket="TKT", ticket_ttl=60)
    monkeypatch.setattr(NotifyRecordingChannel, "default_identity", "op-1")
    serve_worded_line(monkeypatch, answer_not_yes_or_no={"de": "Ja oder nein."})
    assert (await _refusal(b'{"answer": "x"}'))["error"] == "Ja oder nein."


async def test_an_answer_that_is_taken_reads_no_words(wired, monkeypatch):
    await _asked(wired, AnswerFormat.TEXT)
    line = serve_worded_line(monkeypatch)
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "x"}'))
    assert resp.status_code == 200
    assert line.reads == 0


async def test_a_claim_given_no_conversation_refuses_in_the_built_in_words(wired, monkeypatch):
    await _asked(wired, AnswerFormat.TEXT)
    line = serve_worded_line(monkeypatch, answer_not_text={"de": "Bitte Text."})
    resolved = await resolve_claim("TKT")
    assert resolved is not None
    claim = await claim_typed_answer(
        *resolved,
        1,
        ticket="TKT",
        params=None,
        medium_message_id=None,
        reply_to_medium_message_id=None,
        replies=DrawnReplies(),
    )
    assert claim.reason == "answer must be a string"
    assert line.reads == 0


async def test_a_channel_s_claim_is_refused_in_the_route_s_words(wired, monkeypatch):
    await _asked(wired, AnswerFormat.TEXT)
    line = serve_worded_line(monkeypatch, answer_not_text={"de": "Bitte Text.", "fr": "Du texte."})

    async def told() -> str | None:
        url = "https://cb.example/api/interactions/callback/TKT"
        return (await tai42_app.channels.claim_answer(url, 1, medium_message_id=None, params=None, locale=None)).reason

    assert await told() == "Bitte Text."
    line.speaks(_PERSON, "fr")
    assert await told() == "Du texte."


async def test_a_channel_s_claim_is_refused_in_the_language_of_the_message_that_answered(wired, monkeypatch):
    await _asked(wired, AnswerFormat.TEXT)
    line = serve_worded_line(
        monkeypatch, answer_not_text={"de": "Bitte Text.", "fr": "Du texte.", "en": "Text, please."}
    )

    async def told() -> str | None:
        url = "https://cb.example/api/interactions/callback/TKT"
        claim = await tai42_app.channels.claim_answer(url, 1, medium_message_id=None, params=None, locale="fr")
        return claim.reason

    assert await told() == "Du texte."
    line.speaks(_PERSON, "en")
    assert await told() == "Text, please."


async def test_the_signed_in_door_refuses_in_the_route_s_words(wired, monkeypatch):
    await _asked(wired, AnswerFormat.FORM, _NAME_FORM)
    line = serve_worded_line(monkeypatch, field_min_length={"de": "Mindestens {min} Zeichen", "fr": "Min. {min}"})
    with pytest.raises(BadRequestError, match=r"^name: Mindestens 3 Zeichen$"):
        await answer_interaction("i1", {"name": "ab"})
    line.speaks(_PERSON, "fr")
    with pytest.raises(BadRequestError, match=r"^name: Min\. 3$"):
        await answer_interaction("i1", {"name": "ab"})


async def test_the_already_answered_page_reads_in_the_route_s_words(wired, monkeypatch):
    await _asked(wired, AnswerFormat.TEXT)
    await _answered(wired)
    serve_worded_line(monkeypatch)
    assert '<p dir="auto">This interaction has already been answered.</p>' in await _page()
    line = serve_worded_line(monkeypatch, question_already_answered={"de": "Schon <beantwortet>.", "fr": "Déjà."})
    assert '<p dir="auto">Schon <beantwortet>.</p>' in await _page()
    line.speaks(_PERSON, "fr")
    assert '<p dir="auto">Déjà.</p>' in await _page()


_PAGE_FORM = {
    "schema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 3},
            "picks": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}},
            "day": {"type": "string", "format": "date", "unavailableDates": ["sunday"]},
        },
        "required": ["name", "picks"],
    }
}

_BUILT_IN_PAGE = {
    "data-text-refused": "Invalid submission, please check your answers.",
    "data-text-refused-told": "Sorry, that didn't match what the question expects. {reason} Please try again.",
    "data-text-closed": "This question is closed and takes no more answers.",
    "data-text-update_failed": "Sorry, this form could not be updated right now. Please try again.",
    "data-text-update_failed-told": "{reason}",
    "data-text-failed": "Submission failed, please try again.",
    "data-text-network_error": "Network error, please try again.",
    "data-done-heading": "Done",
    "data-done-text": "This interaction has already been answered.",
    "data-submitted-heading": "Done",
    "data-submitted-text": "Your response has been submitted.",
    "data-msg-min_length": "Enter at least 3 characters",
    "data-msg-min_items": "Choose at least 1 option",
    "data-msg-date_unavailable": "That date is unavailable, choose another",
}

_PAGE_TEXTS = {
    "form_refused": {"de": "Bitte prüfen: {fields}", "fr": "À vérifier"},
    "answer_rejected": {"de": "Nein: {reason}", "fr": "Non : {reason}"},
    "question_closed": {"de": "Zu.", "fr": "Fermé."},
    "form_update_failed": {"de": "Geht nicht ({reason})", "fr": "Raté ({reason})"},
    "form_submit_failed": {"de": "Nicht gesendet.", "fr": "Pas envoyé."},
    "network_error": {"de": "Kein Netz.", "fr": "Pas de réseau."},
    "question_already_answered": {"de": "Schon beantwortet.", "fr": "Déjà répondu."},
    "field_required": {"de": "Pflichtfeld.", "fr": "Obligatoire."},
    "field_min_length": {"de": {"one": "{min} Zeichen!", "other": "{min} Zeichen."}, "fr": "Min. {min}"},
    "field_min_items": {"de": {"one": "Eine wählen.", "other": "{min} wählen."}, "fr": "Choisir {min}"},
    "field_date_unavailable": {"de": "Tag belegt.", "fr": "Jour pris."},
}

_GERMAN_PAGE = {
    **_BUILT_IN_PAGE,
    "data-text-refused": "Bitte prüfen:",
    "data-text-refused-told": "Nein: {reason}",
    "data-text-closed": "Zu.",
    "data-text-update_failed": "Geht nicht ({reason})",
    "data-text-update_failed-told": "Geht nicht ({reason})",
    "data-text-failed": "Nicht gesendet.",
    "data-text-network_error": "Kein Netz.",
    "data-done-text": "Schon beantwortet.",
    "data-required": "Pflichtfeld.",
    "data-msg-min_length": "3 Zeichen.",
    "data-msg-min_items": "Eine wählen.",
    "data-msg-date_unavailable": "Tag belegt.",
}

_FRENCH_PAGE = {
    **_GERMAN_PAGE,
    "data-text-refused": "À vérifier",
    "data-text-refused-told": "Non : {reason}",
    "data-text-closed": "Fermé.",
    "data-text-update_failed": "Raté ({reason})",
    "data-text-update_failed-told": "Raté ({reason})",
    "data-text-failed": "Pas envoyé.",
    "data-text-network_error": "Pas de réseau.",
    "data-done-text": "Déjà répondu.",
    "data-required": "Obligatoire.",
    "data-msg-min_length": "Min. 3",
    "data-msg-min_items": "Choisir 1",
    "data-msg-date_unavailable": "Jour pris.",
}


def _carries(page: str, attributes: dict[str, str]) -> None:
    assert [name for name, words in attributes.items() if f'{name}="{words}"' not in page] == []


async def test_the_form_page_carries_the_route_s_words(wired, monkeypatch):
    await _asked(wired, AnswerFormat.FORM, _PAGE_FORM)

    async def read(line: WordedLine) -> str:
        page = await _page()
        assert line.reads == 1
        line.reads = 0
        return page

    built_in = await read(serve_worded_line(monkeypatch))
    _carries(built_in, _BUILT_IN_PAGE)
    # The browser's own prompt tells a missing value where nobody worded it.
    assert "data-required" not in built_in
    line = serve_worded_line(monkeypatch, **_PAGE_TEXTS)
    _carries(await read(line), _GERMAN_PAGE)
    line.speaks(_PERSON, "fr")
    _carries(await read(line), _FRENCH_PAGE)


async def test_the_form_page_carries_a_text_that_its_mark_leaves_empty(wired, monkeypatch):
    await _asked(wired, AnswerFormat.FORM, _PAGE_FORM)
    serve_worded_line(monkeypatch, form_refused={"de": "{fields}"})
    page = await _page()
    # The script reads the text after a refused send: a missing one throws there.
    _carries(page, {"data-text-refused": ""})
    # One that nobody worded draws no line, so the page carries none.
    assert "data-text-step_progress" not in page


async def test_a_sentence_of_the_question_s_own_goes_before_the_route_s(wired, monkeypatch):
    wording = {
        "form": {"fields": {"name": {"required": "Your name?"}, "picks": {"required": "Pick one."}}},
        "answer_page": {"done": {"heading": "Thanks", "text": "All set."}, "submitted": {"text": "Sent."}},
    }
    await _asked(wired, AnswerFormat.FORM, {**_PAGE_FORM, "wording": wording})
    serve_worded_line(monkeypatch, **_PAGE_TEXTS)
    page = await _page()
    _carries(page, {"data-done-heading": "Thanks", "data-done-text": "All set.", "data-submitted-text": "Sent."})
    _carries(page, {"data-required": "Your name?", "data-submitted-heading": "Done"})
    assert 'data-required="Pick one."' in page
    assert "Pflichtfeld." not in page


@pytest.mark.parametrize("words", [*_BUILT_IN_PAGE.values(), "Please choose at least one option."])
def test_the_form_page_s_script_holds_no_sentence(words):
    if len(words.split()) > 1:
        assert words not in FORM_SUBMIT_SCRIPT


_REACTING_FORM = {**_NAME_FORM, "reactions": {"field_changed": ["name"]}}


@pytest.mark.parametrize(
    ("payload", "answered", "values", "status", "code", "built_in"),
    [
        (_NAME_FORM, False, {}, 409, "reaction_unsupported", "interaction is not a reacting form"),
        (_REACTING_FORM, True, {}, 409, "reaction_not_open", "interaction is not open"),
        (_REACTING_FORM, False, [], 400, "reaction_values_not_object", "reaction values must be an object"),
        (
            _REACTING_FORM,
            False,
            {"name": 1},
            400,
            "reaction_values_schema",
            "reaction values do not fit the schema: answer does not match schema at name: 1 is not of type 'string'",
        ),
    ],
)
async def test_the_reaction_door_refuses_in_the_route_s_words(
    wired, monkeypatch, fake_client_ctx, payload, answered, values, status, code, built_in
):
    monkeypatch.setattr(reaction, "client_ctx", fake_client_ctx)
    reacting: dict[str, Any] = {
        "mode": "async",
        "continuation_tool": "resume_tool",
        "continuation_identity": "svc-key",
        "reaction_tool": "react_tool",
        "expiry_at": datetime.now(UTC) + timedelta(seconds=60),
    }
    await _asked(wired, AnswerFormat.FORM, payload, **(reacting if payload is _REACTING_FORM else {}))
    if answered:
        await _answered(wired)
    body = json.dumps({"event": {"kind": "field_changed", "field": "name"}, "values": values}).encode()

    async def refused() -> str:
        resp = await router.callback_react(make_request("POST", path_params={"ticket": "TKT"}, body=body))
        assert resp.status_code == status
        return response_error(resp)

    serve_worded_line(monkeypatch)
    assert await refused() == built_in
    line = serve_worded_line(monkeypatch, **{code: {"de": "Nein.", "fr": "Non."}})
    assert await refused() == "Nein."
    line.speaks(_PERSON, "fr")
    assert await refused() == "Non."


async def _withdrawn(wired) -> None:
    response = InteractionResponse(interaction_id="i1", answer=None, answered_by="t", answered_at=datetime.now(UTC))
    assert await wired.store.record_withdrawal(wired.fake, response, "g1", cause="cancelled")


async def _ended_error(body: bytes = b'{"answer": "x"}') -> str:
    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=body))
    assert resp.status_code == 409
    return response_error(resp)


async def test_an_answer_to_a_withdrawn_question_is_refused_in_the_route_s_words(wired, monkeypatch, caplog):
    await _asked(wired, AnswerFormat.TEXT)
    await _withdrawn(wired)

    serve_worded_line(monkeypatch).sent("i1", _PERSON)
    with caplog.at_level(logging.INFO, logger=callback_claim.logger.name):
        assert await _ended_error() == "This question is no longer available."
    assert "ask i1 was withdrawn (cancelled)" in caplog.text
    line = serve_worded_line(monkeypatch, question_unavailable={"de": "Frage weg.", "fr": "Question partie."})
    line.sent("i1", _PERSON)
    assert await _ended_error() == "Frage weg."
    line.speaks(_PERSON, "fr")
    assert await _ended_error() == "Question partie."


async def test_a_withdrawn_question_sent_into_no_conversation_is_refused_in_the_built_in_words(wired, monkeypatch):
    await _asked(wired, AnswerFormat.TEXT)
    await _withdrawn(wired)
    serve_worded_line(monkeypatch, question_unavailable={"de": "Frage weg."})

    assert await _ended_error() == "This question is no longer available."


async def test_a_reaction_of_a_withdrawn_form_is_refused_in_the_route_s_words(wired, monkeypatch, fake_client_ctx):
    monkeypatch.setattr(reaction, "client_ctx", fake_client_ctx)
    await _asked(wired, AnswerFormat.FORM, _NAME_FORM)
    await _withdrawn(wired)
    serve_worded_line(monkeypatch, reaction_not_open={"de": "Nicht offen."}).sent("i1", _PERSON)

    resp = await router.callback_react(make_request("POST", path_params={"ticket": "TKT"}, body=_REACT_BODY))

    assert (resp.status_code, response_error(resp)) == (409, "Nicht offen.")


async def test_a_form_that_takes_no_submission_is_refused_in_the_route_s_words(wired, monkeypatch):
    async def closed(*_args: Any) -> None:
        raise FormReactionClosedError("interaction is not a reacting form")

    monkeypatch.setattr(callback_claim, "enforce_submitted_check", closed)
    await _asked(wired, AnswerFormat.FORM, _NAME_FORM)
    body = b'{"answer": {"name": "abc"}}'

    serve_worded_line(monkeypatch)
    assert await _ended_error(body) == "This question is no longer available."
    line = serve_worded_line(monkeypatch, question_unavailable={"de": "Frage weg.", "fr": "Question partie."})
    assert await _ended_error(body) == "Frage weg."
    line.speaks(_PERSON, "fr")
    assert await _ended_error(body) == "Question partie."


_CHECKED_FORM = {
    "schema": {
        "type": "object",
        "properties": {"slot": {"type": "string", "title": "Time"}, "size": {"type": "string"}},
    },
    "reactions": {"submitted": True, "field_changed": ["slot"]},
}
_REACT_BODY = b'{"event": {"kind": "field_changed", "field": "slot"}, "values": {"slot": "9am"}}'


async def _checked_form(wired, monkeypatch, fake_client_ctx, handler: Callable[..., Any]) -> None:
    """Hold a form whose handler is run by ``handler``."""
    for module in (reaction, reaction_failed):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(reaction, "_run_reaction", handler)
    await _asked(
        wired,
        AnswerFormat.FORM,
        _CHECKED_FORM,
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        reaction_tool="react_tool",
        expiry_at=datetime.now(UTC) + timedelta(seconds=60),
    )


async def _told_by_each(doors: Sequence[Callable[[], Awaitable[str]]]) -> list[str]:
    return [await door() for door in doors]


async def _signed_in(act: Callable[[], Awaitable[Any]], refusal: type[Exception]) -> str:
    with pytest.raises(refusal) as refused:
        await act()
    return str(refused.value)


async def test_a_form_its_own_check_refuses_is_told_by_the_check_s_own_words_alone(wired, monkeypatch, fake_client_ctx):
    async def handler(**_run: Any) -> dict[str, Any]:
        return {"errors": {"slot": "Schon vergeben.", "size": "Zu klein."}}

    await _checked_form(wired, monkeypatch, fake_client_ctx, handler)

    async def page() -> str:
        told = await _refusal(b'{"answer": {"slot": "9am"}}')
        assert told["errors"] == {"slot": "Schon vergeben.", "size": "Zu klein."}
        return told["error"]

    async def signed_in() -> str:
        return await _signed_in(lambda: answer_interaction("i1", {"slot": "9am"}), BadRequestError)

    assert await _told_by_each([page, signed_in]) == ["Time: Schon vergeben.; size: Zu klein."] * 2


async def test_a_form_whose_handler_fails_is_told_in_the_route_s_words(wired, monkeypatch, fake_client_ctx):
    async def handler(**_run: Any) -> None:
        raise FormReactionHandlerError("reaction handler 'react_tool' failed")

    await _checked_form(wired, monkeypatch, fake_client_ctx, handler)
    event, values = {"kind": "field_changed", "field": "slot"}, {"slot": "9am"}

    async def page_answer() -> str:
        body = b'{"answer": {"slot": "9am"}}'
        resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=body))
        assert resp.status_code == 502
        return response_error(resp)

    async def signed_in_answer() -> str:
        return await _signed_in(lambda: answer_interaction("i1", values), UpstreamError)

    async def page_reaction() -> str:
        resp = await router.callback_react(make_request("POST", path_params={"ticket": "TKT"}, body=_REACT_BODY))
        assert resp.status_code == 502
        return response_error(resp)

    async def signed_in_reaction() -> str:
        return await _signed_in(lambda: react_interaction("i1", event, values), UpstreamError)

    async def channel_reaction() -> str:
        url = "https://cb.example/api/interactions/callback/TKT"
        claim = await tai42_app.channels.react(url, event, values, locale=None)
        assert claim.refused is None
        assert claim.failed is not None
        return claim.failed

    answers, reactions = [page_answer, signed_in_answer], [page_reaction, signed_in_reaction, channel_reaction]
    serve_worded_line(monkeypatch)
    assert await _told_by_each(answers) == ["Submission failed, please try again."] * 2
    not_updated = "Sorry, this form could not be updated right now. Please try again."
    assert await _told_by_each(reactions) == [not_updated] * 3
    line = serve_worded_line(
        monkeypatch,
        form_submit_failed={"de": "Nicht gesendet.", "fr": "Pas envoyé."},
        form_update_failed={"de": "Nicht erneuert. {reason}", "fr": "Pas mis à jour. {reason}"},
    )
    assert await _told_by_each(answers) == ["Nicht gesendet."] * 2
    assert await _told_by_each(reactions) == ["Nicht erneuert."] * 3
    line.speaks(_PERSON, "fr")
    assert await _told_by_each(answers) == ["Pas envoyé."] * 2
    assert await _told_by_each(reactions) == ["Pas mis à jour."] * 3


async def test_a_channel_s_reaction_is_told_in_the_language_of_the_person_s_request(
    wired, monkeypatch, fake_client_ctx
):
    async def handler(**_run: Any) -> None:
        raise FormReactionHandlerError("reaction handler 'react_tool' failed")

    await _checked_form(wired, monkeypatch, fake_client_ctx, handler)
    serve_worded_line(
        monkeypatch,
        form_update_failed={"de": "Nicht erneuert.", "fr": "Pas mis à jour."},
        reaction_values_not_object={"de": "Keine Werte.", "fr": "Pas de valeurs."},
    )
    event, url = {"kind": "field_changed", "field": "slot"}, "https://cb.example/api/interactions/callback/TKT"

    failed = await tai42_app.channels.react(url, event, {"slot": "9am"}, locale="fr")
    refused = await tai42_app.channels.react(url, event, [], locale="fr")

    assert (failed.failed, refused.refused) == ("Pas mis à jour.", "Pas de valeurs.")


_FRENCH_BROWSER = {"accept-language": "fr-FR,fr;q=0.9"}


def _posted(body: bytes, headers: dict[str, str] | None) -> Request:
    return make_request("POST", path_params={"ticket": "TKT"}, body=body, headers=headers)


async def test_the_answer_page_refuses_in_the_browser_s_language(wired, monkeypatch):
    await _asked(wired, AnswerFormat.FORM, _NAME_FORM)
    serve_worded_line(monkeypatch, field_required={"de": "Pflichtfeld.", "fr": "Obligatoire."})

    async def told(headers: dict[str, str] | None) -> str:
        return response_error(await router.callback(_posted(b'{"answer": {}}', headers)))

    assert (await told(_FRENCH_BROWSER), await told(None)) == ("Obligatoire.", "Pflichtfeld.")


async def test_the_form_page_carries_its_texts_in_the_browser_s_language(wired, monkeypatch):
    await _asked(wired, AnswerFormat.FORM, _PAGE_FORM)
    serve_worded_line(monkeypatch, **_PAGE_TEXTS)
    _carries(await _page(_FRENCH_BROWSER), _FRENCH_PAGE)
    _carries(await _page(), _GERMAN_PAGE)


async def test_the_done_page_reads_in_the_browser_s_language(wired, monkeypatch):
    await _asked(wired, AnswerFormat.TEXT)
    await _answered(wired)
    serve_worded_line(monkeypatch, question_already_answered={"de": "Schon beantwortet.", "fr": "Déjà."})
    assert '<p dir="auto">Déjà.</p>' in await _page(_FRENCH_BROWSER)
    assert '<p dir="auto">Schon beantwortet.</p>' in await _page()


async def test_the_reaction_page_door_tells_a_failure_in_the_browser_s_language(wired, monkeypatch, fake_client_ctx):
    async def handler(**_run: Any) -> None:
        raise FormReactionHandlerError("reaction handler 'react_tool' failed")

    await _checked_form(wired, monkeypatch, fake_client_ctx, handler)
    line = serve_worded_line(
        monkeypatch,
        form_update_failed={"de": "Nicht erneuert.", "fr": "Pas mis à jour."},
        reaction_not_open={"de": "Nicht offen.", "fr": "Pas ouvert."},
    )
    line.sent("i1", _PERSON)

    async def told(headers: dict[str, str] | None) -> tuple[int, str]:
        resp = await router.callback_react(_posted(_REACT_BODY, headers))
        return resp.status_code, response_error(resp)

    assert [await told(_FRENCH_BROWSER), await told(None)] == [(502, "Pas mis à jour."), (502, "Nicht erneuert.")]
    await _withdrawn(wired)
    assert [await told(_FRENCH_BROWSER), await told(None)] == [(409, "Pas ouvert."), (409, "Nicht offen.")]
