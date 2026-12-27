"""The one order of a conversation's languages, and what a turn carries of it to its target."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tai42_contract.conversations import ChannelConversationRoute, ConversationRoute, Person, PersonAddress

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.language import conversation_locales
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.turn.context import (
    _conversation_state_context,
    _turn_block,
)

from .._fakes.stated_languages import StatedLanguages
from .conftest import NO_REPLY_WINDOW, NO_UNSEEN


def _route(locale: str | None = None) -> ConversationRoute:
    return ChannelConversationRoute(
        owner="svc",
        route_name="r",
        door="channel:telegram",
        target_kind="tool",
        target_name="a",
        runs_as="svc",
        our_identity="42",
        runs_as_fingerprint="fp",
        locale=locale,
    )


def _record(locale: str | None) -> ConversationRecord:
    return ConversationRecord(
        message_id="m",
        route_name="r",
        door="channel:telegram",
        thread_id="th",
        client_address="c",
        our_identity="42",
        provider_message_id="1",
        origin="client",
        inbound_text="hi",
        inbound_locale=locale,
        delivery_status=DeliveryStatus.ACCEPTED,
        created_at=time.time(),
        updated_at=time.time(),
    )


def _person(locale: str | None) -> Person:
    return Person(
        person_id="p1",
        target_kind="tool",
        target_name="a",
        created_at=datetime.now(UTC),
        addresses=[
            PersonAddress(
                door="channel:telegram",
                routes=["r"],
                our_identity="42",
                address="c",
                linked_at=datetime.now(UTC),
            )
        ],
        locale=locale,
    )


@pytest.fixture
def stated(monkeypatch):
    """What the run stated per thread; empty until a test states something."""
    records = StatedLanguages()
    manager = SimpleNamespace(records=records)
    monkeypatch.setattr(cache, "get_conversations_manager", lambda: manager)
    return records.by_thread


async def _locales(*, person: str | None, hint: str | None, route: str | None) -> tuple[str, ...]:
    return await conversation_locales(_route(route), thread_id="th", person=_person(person), inbound_locale=hint)


async def test_the_languages_are_the_stated_the_person_s_the_message_s_and_the_route_s_in_this_order(stated) -> None:
    stated["th"] = "de"
    assert await _locales(person="en", hint="he", route="fr") == ("de", "en", "he", "fr")
    del stated["th"]
    assert await _locales(person="en", hint="he", route="fr") == ("en", "he", "fr")
    assert await _locales(person=None, hint="he", route="fr") == ("he", "fr")
    assert await _locales(person=None, hint=None, route="fr") == ("fr",)
    assert await _locales(person=None, hint=None, route=None) == ()


async def test_each_language_is_followed_by_its_shorter_forms_and_named_once(stated) -> None:
    stated["th"] = "de-CH"
    assert await _locales(person="de", hint="zh-Hant-TW", route="de-CH") == (
        "de-CH",
        "de",
        "zh-Hant-TW",
        "zh-Hant",
        "zh",
    )


async def test_another_thread_s_stated_language_is_not_read(stated) -> None:
    stated["other"] = "de"
    assert await _locales(person=None, hint=None, route="fr") == ("fr",)


async def test_a_conversation_with_no_route_and_no_person_keeps_its_message_s_language(stated) -> None:
    assert await conversation_locales(None, thread_id="th", person=None, inbound_locale="he-IL") == ("he-IL", "he")


@pytest.mark.parametrize(("locales", "locale"), [(("he-IL", "he", "fr"), "he-IL"), ((), None)])
def test_the_payload_s_subject_and_the_state_context_carry_the_languages(locales, locale) -> None:
    block = _turn_block(
        _record(None),
        _route(),
        address="+15550002222",
        person=_person(None),
        thread_id="th",
        reply_window=NO_REPLY_WINDOW,
        unseen=NO_UNSEEN,
        locales=locales,
    )
    subject = block["subject"]
    assert isinstance(subject, dict)
    assert subject["locale"] == locale

    context = _conversation_state_context(_route(), _record(None), _person(None), locales=locales, actor="u")
    assert context.candidates is not None
    assert context.candidates.locales == locales
