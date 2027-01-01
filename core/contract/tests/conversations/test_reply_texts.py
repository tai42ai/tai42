"""The replies a person reads by code: the route's catalogue, a reply's declaration and what a text of it carries."""

from __future__ import annotations

import re
from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.conversations import (
    LocalizedReplyText,
    PluralForms,
    ReplyTemplate,
    ReplyTextDeclaration,
    ReplyTexts,
)

_FORMS = {"one": "{min} left", "other": "{min} of them left"}


def _declared(**members: Any) -> ReplyTextDeclaration:
    fields: dict[str, Any] = {"code": "too_short", "description": "A text is short.", "default": "Short", **members}
    return ReplyTextDeclaration(**fields)


def test_a_catalogue_holds_any_code_by_language():
    texts = ReplyTexts.model_validate({"error": {"pt-br": "Desculpe."}, "too_short": {"de": _FORMS}})
    assert texts.model_dump(mode="json") == {"error": {"pt-BR": "Desculpe."}, "too_short": {"de": _FORMS}}
    assert ReplyTexts.model_validate_json(texts.model_dump_json()) == texts
    assert texts.root["error"] == LocalizedReplyText({"pt-BR": "Desculpe."})


@pytest.mark.parametrize("code", ["", "Error", "1st", "too-short", "too short", "error\n"])
def test_a_catalogue_refuses_a_code_that_is_no_slug(code: str):
    with pytest.raises(ValidationError, match="a reply's code must match"):
        ReplyTexts.model_validate({code: {"en": "Sorry."}})


@pytest.mark.parametrize("empty", [{}, {"error": {}}])
def test_an_empty_catalogue_or_reply_is_refused(empty: dict[str, Any]):
    with pytest.raises(ValidationError, match="at least 1 item"):
        ReplyTexts.model_validate(empty)


@pytest.mark.parametrize(
    "bad", ["", "   ", "x" * 2001, 5, {"one": "One"}, {"other": " "}, {"several": "x", "other": "y"}]
)
def test_a_text_that_is_blank_over_long_or_no_plural_forms_is_refused(bad: object):
    with pytest.raises(ValidationError):
        ReplyTexts.model_validate({"error": {"en": "Sorry.", "es": bad}})


def test_a_malformed_language_and_two_spellings_of_one_are_refused():
    with pytest.raises(ValidationError, match="not a well-formed BCP 47 language tag"):
        ReplyTexts.model_validate({"error": {"not a locale": "Sorry."}})
    with pytest.raises(ValidationError, match="two texts are given for the language 'de'"):
        ReplyTexts.model_validate({"error": {"de": "Entschuldigung.", "DE": "Verzeihung."}})


def test_the_text_held_is_the_first_language_the_code_is_written_in():
    texts = ReplyTexts.model_validate({"error": {"de": "Entschuldigung.", "fr": "Désolé.", "en": "x" * 2000}})
    assert texts.held("error", ("de-CH", "de", "fr")) == ("de", "Entschuldigung.")
    assert texts.held("error", ("fr", "de")) == ("fr", "Désolé.")
    assert texts.held("error", ("en",)) == ("en", "x" * 2000)
    assert texts.held("error", ("it",)) is None
    assert texts.held("error", ()) is None
    assert texts.held("slow_down", ("de",)) is None


def test_plural_forms_read_a_category_left_out_as_other():
    forms = PluralForms.model_validate(_FORMS)
    assert (forms.form("one"), forms.form("few")) == ("{min} left", "{min} of them left")


def test_a_literal_reply_draws_a_brace_as_written():
    declaration = _declared()
    declaration.check_text("Oops {not a token}")
    assert declaration.fill("Oops {not a token}", {}) == "Oops {not a token}"


def test_a_text_carries_the_marks_its_reply_declares():
    declaration = _declared(default="{code} until {end}", tokens=("code", "end"), required_tokens=("code",))
    declaration.check_text("Only {code}, { alone")
    # An empty value at the end leaves no blank behind.
    assert declaration.fill("{code} {end}", {"code": "A1", "end": ""}) == "A1"
    # A value is never read for marks of its own.
    assert declaration.fill("{code}/{end}/{code}", {"code": "{end}", "end": "noon"}) == "{end}/noon/{end}"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("Until {end}", "must carry {code}"),
        ("{code} {who}", "may carry only {code}, {end}, got {who}"),
        ("{code!r}", "may carry only {code}, {end}, got {code!r}"),
        ("{} {code}", "may carry only {code}, {end}, got {}"),
        ({"other": "{code}"}, "takes one text, not plural forms"),
    ],
)
def test_a_text_its_reply_could_not_be_drawn_with_is_refused(text: Any, message: str):
    declaration = _declared(default="{code} until {end}", tokens=("code", "end"), required_tokens=("code",))
    with pytest.raises(ValueError, match=re.escape(message)):
        declaration.check_text(PluralForms.model_validate(text) if isinstance(text, dict) else text)


def test_a_reply_that_counts_takes_plural_forms_or_one_text():
    declaration = _declared(default=_FORMS, tokens=("min",), plural_token="min")
    declaration.check_text("{min} left")
    declaration.check_text(PluralForms({"other": "{min} left"}))
    with pytest.raises(ValueError, match=re.escape("may carry only {min}, got {max}")):
        declaration.check_text(PluralForms({"one": "{max}", "other": "{min} left"}))


@pytest.mark.parametrize(
    "members",
    [
        {"code": "Too-Short"},
        {"description": " "},
        {"default": " "},
        {"default": "{who}", "tokens": ("code",)},
        {"default": "None", "tokens": ("code",), "required_tokens": ("code",)},
        {"required_tokens": ("code",)},
        {"plural_token": "min"},
        {"default": {"other": "Short"}},
        {"texts": "unknown"},
    ],
)
def test_a_declaration_that_does_not_hold_together_is_refused(members: dict[str, Any]):
    with pytest.raises(ValidationError):
        _declared(**members)


def test_a_template_dumps_its_forms_for_a_page_that_fills_it():
    template = ReplyTemplate(text=PluralForms.model_validate(_FORMS), locale="de", plural_token="min")
    assert template.model_dump(mode="json") == {"text": _FORMS, "locale": "de", "plural_token": "min"}
