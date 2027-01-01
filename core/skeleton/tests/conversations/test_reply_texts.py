"""The text of each reply in one conversation, as the platform and a channel draw it."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.conversations import (
    ChannelConversationRoute,
    ConversationRoute,
    PluralForms,
    ReplyTemplate,
    ReplyTextDeclaration,
    ResolvedReplyTexts,
)
from tai42_contract.interactions import FormShapeKind, shape_reply
from tests._fakes.addressing_channels import NotifyRecordingChannel
from tests._fakes.stated_languages import StatedLanguages
from tests._fakes.target_configs import NoTargetConfigs

from tai42_skeleton.conversations import cache as conversations_cache
from tai42_skeleton.conversations.reply_codes import PLATFORM_REPLY_TEXTS
from tai42_skeleton.conversations.reply_texts import resolved_reply_texts
from tai42_skeleton.conversations.thread_ids import route_thread_id


def _route(reply_texts: dict[str, Any] | None = None, locale: str | None = None) -> ChannelConversationRoute:
    return ChannelConversationRoute.model_validate(
        {
            "owner": "svc",
            "route_name": "line-a",
            "door": "channel:fakechan",
            "target_kind": "agent",
            "target_name": "assistant",
            "our_identity": "op-1",
            "reply_texts": reply_texts,
            "locale": locale,
        }
    )


def test_an_unset_reply_reads_its_built_in_text():
    for route in (None, _route(), _route({"error": {"de": "Fehler."}})):
        texts = resolved_reply_texts(route, ("fr",))
        assert isinstance(texts, ResolvedReplyTexts)
        assert texts.text("error") == "Sorry, something went wrong handling your message. Please try again."


def test_a_set_reply_reads_in_the_first_language_it_holds():
    route = _route({"error": {"de": "Fehler.", "en": "Oops {x}."}})
    assert resolved_reply_texts(route, ("de-CH", "de", "en")).text("error") == "Fehler."
    assert resolved_reply_texts(route, ("fr", "en")).text("error") == "Oops {x}."


def test_a_reply_s_marks_are_filled():
    route = _route({"answer_rejected": {"de": "Nein: {reason}"}})
    assert resolved_reply_texts(route, ("de",)).text("answer_rejected", reason="{reason} $&") == "Nein: {reason} $&"
    assert resolved_reply_texts(route, ()).text("answer_rejected", reason="Too short.") == (
        "Sorry, that didn't match what the question expects. Too short. Please try again."
    )


@pytest.mark.parametrize(
    ("fields", "text"),
    [
        ("", "Invalid submission, please check your answers."),
        ("Email: Required", "Invalid submission, please check your answers. Email: Required"),
    ],
)
def test_a_refused_form_names_the_fields_it_is_given(fields: str, text: str):
    assert resolved_reply_texts(None, ()).text("form_refused", fields=fields) == text


@pytest.mark.parametrize(
    ("number", "text"),
    [
        (1, "Enter at least 1 character"),
        (1.0, "Enter at least 1 character"),
        (0, "Enter at least 0 characters"),
        (3, "Enter at least 3 characters"),
        (9.5, "Enter at least 9.5 characters"),
        (10**30, f"Enter at least {10**30} characters"),
    ],
)
def test_a_built_in_count_reads_in_the_form_of_the_number_shown(number: float, text: str):
    assert resolved_reply_texts(None, ()).text("field_min_length", min=number) == text


@pytest.mark.parametrize(
    ("locale", "number", "form"),
    [
        ("ru", 1, "one"),
        ("ru-RU", 3, "few"),
        ("ru", 5, "many"),
        ("ru", 1.5, "other"),
        # A category its forms leave out, and a language with no rule of its own.
        ("ar", 2, "other"),
        ("tlh", 1, "other"),
    ],
)
def test_a_set_count_reads_in_the_form_of_its_own_language(locale: str, number: float, form: str):
    forms = {category: category for category in ("one", "few", "many", "other")}
    route = _route({"field_min_length": {locale: forms}})
    assert resolved_reply_texts(route, (locale,)).text("field_min_length", min=number) == form


def test_one_text_serves_every_count():
    route = _route({"field_max_items": {"de": "Höchstens {max}"}})
    assert resolved_reply_texts(route, ("de",)).text("field_max_items", max=1) == "Höchstens 1"


def test_a_template_is_the_text_unfilled_with_its_language():
    route = _route({"field_max_items": {"de": "Höchstens {max}"}})
    texts = resolved_reply_texts(route, ("de",))
    assert texts.template("field_max_items") == ReplyTemplate(text="Höchstens {max}", locale="de", plural_token="max")
    assert texts.template("field_min_items") == ReplyTemplate(
        text=PluralForms({"one": "Choose at least {min} option", "other": "Choose at least {min} options"}),
        locale="en",
        plural_token="min",
    )


def test_a_reply_drawn_wrongly_raises():
    texts = resolved_reply_texts(None, ())
    with pytest.raises(KeyError):
        texts.text("eror")
    with pytest.raises(KeyError):
        texts.template("eror")
    for tokens in ({}, {"min": 1, "max": 2}):
        with pytest.raises(ValueError, match="is drawn with"):
            texts.text("field_min_length", **tokens)
    with pytest.raises(TypeError, match="takes a number"):
        texts.text("field_min_length", min="3")


def test_every_broken_form_shape_has_its_text():
    params = {
        "type": "integer",
        "format": "email",
        "by": "date",
        **dict.fromkeys(("minLength", "maxLength", "minimum", "maximum", "minItems", "maxItems", "minDays"), 2),
        "minDate": "2027-01-10",
        "maxDate": "2027-01-10",
    }
    texts = resolved_reply_texts(None, ())
    for kind in FormShapeKind:
        code, tokens = shape_reply(kind, params)
        assert "{" not in texts.text(code, **tokens)


class _OwnReplies(NotifyRecordingChannel):
    reply_texts = (
        ReplyTextDeclaration(code="visit_over", description="The visit ended.", default="Your visit is over."),
    )


class _RoutesManager:
    durable = True
    target_configs = NoTargetConfigs()

    def __init__(self, route: ConversationRoute) -> None:
        self.route = route
        self.records = StatedLanguages()

    async def list_routes(self) -> tuple[dict[str, ConversationRoute], int]:
        return {self.route.route_name: self.route}, 0


@pytest.fixture
def line(monkeypatch, register_channel) -> _RoutesManager:
    """A line of ``fakechan`` at ``op-1`` that words replies of the platform's and of its channel's."""
    register_channel("fakechan", _OwnReplies())
    words = {tag: f"{tag} gone" for tag in ("de", "fr", "it")}
    manager = _RoutesManager(_route({"question_unavailable": words, "visit_over": words}, locale="it"))
    monkeypatch.setattr(conversations_cache, "get_conversations_manager", lambda: manager)
    return manager


async def _drawn(**conversation: Any) -> tuple[str, str]:
    texts = await tai42_app.conversations.reply_texts(channel="fakechan", **conversation)
    return texts.text("question_unavailable"), texts.text("visit_over")


async def test_a_channel_draws_the_texts_of_the_conversation_s_language(line):
    assert await _drawn(our_identity="op-1", client_address=" alice ", inbound_locale="fr-CA") == ("fr gone", "fr gone")
    line.records.by_thread[route_thread_id("line-a", "alice")] = "de"
    assert await _drawn(our_identity="op-1", client_address="alice", inbound_locale="fr") == ("de gone", "de gone")
    # Another person of the same line reads the line's own language.
    assert await _drawn(our_identity="op-1", client_address="bob", inbound_locale=None) == ("it gone", "it gone")


async def test_before_a_person_is_known_the_hint_then_the_line_s_language_decides(line):
    assert await _drawn(our_identity="op-1", client_address=None, inbound_locale="fr") == ("fr gone", "fr gone")
    assert await _drawn(our_identity="op-1", client_address=None, inbound_locale="es") == ("it gone", "it gone")


@pytest.mark.parametrize("identity", [None, "op-2"])
async def test_where_no_route_serves_the_identity_the_built_in_texts_are_drawn(line, identity):
    built_in = ("This question is no longer available.", "Your visit is over.")
    assert await _drawn(our_identity=identity, client_address="alice", inbound_locale="fr") == built_in


async def test_without_a_store_the_built_in_texts_are_drawn(line, monkeypatch):
    monkeypatch.setattr(line, "durable", False, raising=False)
    assert (await _drawn(our_identity="op-1", client_address="alice", inbound_locale=None))[1] == "Your visit is over."


def test_the_platform_s_own_draws_hold_no_channel_s_reply():
    assert "visit_over" not in PLATFORM_REPLY_TEXTS
    with pytest.raises(KeyError):
        resolved_reply_texts(_route(), ()).text("visit_over")
