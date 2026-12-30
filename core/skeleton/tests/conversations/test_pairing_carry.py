"""What a link and an unlink carry of a conversation: its operator hold, its stated language and the person's own."""

from __future__ import annotations

from datetime import UTC, datetime
from itertools import count

import pytest
from tai42_contract.conversations import Person

from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.mode import ConversationModeStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.thread_ids import person_thread_id, route_thread_id

from .conftest import FakeChannel, FakeManager, _settle, _store, person_address
from .pairing_harness import (
    ASSISTANT_TARGET,
    LINK_CODE_RE,
    answer_of,
    pairing_channel_route,
    person_store,
    seed_target_config,
    wire_pairing,
)

_US, _US_B = "+15550001111", "+15550009999"
_FIRST, _SECOND, _THIRD = "+1000", "+2000", "+3000"
_NUMBERS = count()

_EITHER_SIDE = pytest.mark.parametrize("marked", [_FIRST, _SECOND], ids=["the-minting-side", "the-redeeming-side"])


@pytest.fixture
def heard(conversations_env, monkeypatch) -> list[str]:
    """Two routes of one target with multichannel on; the messages its tool was run for."""
    seed_target_config(conversations_env)
    messages: list[str] = []

    def run(kwargs: dict) -> str:
        messages.append(kwargs["message"])
        return "ok"

    routes = (pairing_channel_route("line-a", our_identity=_US), pairing_channel_route("line-b", our_identity=_US_B))
    wire_pairing(monkeypatch, FakeManager(*routes), FakeChannel(), run)
    return messages


def _modes() -> ConversationModeStore:
    return ConversationModeStore(ConversationsSettings())


def _line(address: str, route: str = "line-a") -> str:
    return route_thread_id(route, address)


async def _say(address: str, text: str, our_identity: str = _US) -> str:
    """The message id of ``text`` from ``address``, its turn over."""
    mid = await turn_module.accept(
        "twilio",
        our_identity,
        address,
        address,
        text,
        f"P{next(_NUMBERS)}",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    return mid


async def _link(minting: str, redeeming: str) -> None:
    code = LINK_CODE_RE.search(await answer_of(await _say(minting, "/link")))
    assert code is not None
    assert "now linked" in await answer_of(await _say(redeeming, code.group(0)))


async def _person(address: str) -> Person:
    person = await person_store().get_person(ASSISTANT_TARGET, door="channel:twilio", our_identity=_US, address=address)
    assert person is not None
    return person


async def _own_thread(address: str) -> str:
    return person_thread_id((await _person(address)).person_id)


async def _standing(thread_id: str) -> tuple[str | None, str | None]:
    """The mode override and the stated language that stand on ``thread_id``."""
    return await _modes().get_mode(thread_id), await _store().get_thread_locale(thread_id)


async def _stand(thread_id: str, *, mode: str | None = None, locale: str | None = None) -> None:
    if mode is not None:
        await _modes().set_mode(thread_id, mode)
    if locale is not None:
        await _store().set_thread_locale(thread_id, locale)


# -- a link --------------------------------------------------------------------


@_EITHER_SIDE
async def test_a_hold_set_before_a_link_holds_the_joined_conversation(heard, marked):
    await _say(_FIRST, "hi")
    await _say(_SECOND, "hi")
    await _stand(_line(marked), mode="manual")
    await _link(_FIRST, _SECOND)
    heard.clear()

    await _say(_FIRST, "anyone there?")
    await _say(_SECOND, "anyone here?")

    assert heard == []
    assert await _standing(await _own_thread(_FIRST)) == ("manual", None)
    assert await _standing(_line(marked)) == (None, None)


@_EITHER_SIDE
async def test_a_language_stated_before_a_link_is_the_joined_conversation_s(heard, marked):
    await _stand(_line(marked), locale="he")
    await _link(_FIRST, _SECOND)

    assert await _standing(await _own_thread(_FIRST)) == (None, "he")
    assert await _standing(_line(marked)) == (None, None)


async def test_two_stated_languages_leave_the_redeeming_person_s(heard):
    await _stand(_line(_FIRST), locale="he")
    await _stand(_line(_SECOND), locale="fr")
    await _link(_FIRST, _SECOND)

    assert await _standing(await _own_thread(_FIRST)) == (None, "fr")
    assert [await _standing(_line(address)) for address in (_FIRST, _SECOND)] == [(None, None)] * 2


async def test_a_released_conversation_joins_with_no_override(heard):
    await _stand(_line(_FIRST), mode="agent")
    await _link(_FIRST, _SECOND)

    assert await _standing(await _own_thread(_FIRST)) == (None, None)
    assert await _standing(_line(_FIRST)) == (None, None)


@pytest.mark.parametrize("held", [_FIRST, _THIRD], ids=["the-linked-person", "the-third-chat"])
async def test_a_third_chat_joins_the_hold_and_the_language(heard, held):
    await _link(_FIRST, _SECOND)
    before = await _own_thread(_FIRST) if held == _FIRST else _line(_THIRD)
    await _stand(before, mode="manual", locale="he")
    await _link(_FIRST, _THIRD)

    joined = await _own_thread(_THIRD)
    assert await _standing(joined) == ("manual", "he")
    for thread_id in {before, _line(_THIRD)} - {joined}:
        assert await _standing(thread_id) == (None, None)


async def test_an_older_third_chat_takes_over_the_absorbed_person_s_own_thread(heard):
    await _say(_THIRD, "hi")
    await _link(_FIRST, _SECOND)
    absorbed = await _own_thread(_FIRST)
    await _stand(absorbed, mode="manual", locale="he")
    await _link(_FIRST, _THIRD)

    joined = await _own_thread(_FIRST)
    assert joined != absorbed
    assert await _standing(joined) == ("manual", "he")
    assert await _standing(absorbed) == (None, None)


async def test_a_release_on_the_joined_conversation_outlives_a_later_link(heard):
    await _stand(_line(_FIRST), mode="manual")
    await _link(_FIRST, _SECOND)
    await _modes().delete_mode(await _own_thread(_FIRST))
    await _link(_FIRST, _THIRD)

    assert await _standing(await _own_thread(_FIRST)) == (None, None)


async def test_the_redeeming_conversation_s_language_goes_before_its_address_s_other_route(heard, conversations_env):
    address = person_address(_SECOND, routes=("line-b", "line-a"))
    conversations_env.seed_person(_seeded("p-redeemer", address))
    await _stand(_line(_SECOND, "line-b"), locale="fr")
    await _stand(_line(_SECOND), locale="de")
    await _link(_FIRST, _SECOND)

    assert await _standing(await _own_thread(_SECOND)) == (None, "de")
    assert await _standing(_line(_SECOND, "line-b")) == (None, None)


@_EITHER_SIDE
async def test_the_person_s_language_survives_a_link(heard, marked):
    await _say(_FIRST, "hi")
    await _say(_SECOND, "hi")
    await person_store().set_locale((await _person(marked)).person_id, "he")
    await _link(_FIRST, _SECOND)

    assert (await _person(_FIRST)).locale == "he"


# -- an unlink -----------------------------------------------------------------


def _seeded(person_id: str, *addresses) -> Person:
    return Person(
        person_id=person_id,
        target_kind=ASSISTANT_TARGET.target_kind,
        target_name=ASSISTANT_TARGET.target_name,
        created_at=datetime.now(UTC),
        addresses=list(addresses),
    )


async def test_an_unlink_that_leaves_one_address_gives_both_conversations_what_stood(heard, conversations_env):
    conversations_env.seed_person(
        _seeded("p", person_address(_FIRST, routes=("line-a",)), person_address(_SECOND, routes=("line-a", "line-b")))
    )
    await _stand(person_thread_id("p"), mode="manual", locale="he")
    assert "no longer linked" in await answer_of(await _say(_SECOND, "/unlink"))

    for thread_id in (_line(_FIRST), _line(_SECOND), _line(_SECOND, "line-b")):
        assert await _standing(thread_id) == ("manual", "he")
    assert await _standing(person_thread_id("p")) == (None, None)

    await _say(_FIRST, "anyone there?")
    await _say(_SECOND, "anyone here?")
    assert heard == []


async def test_an_unlink_that_leaves_two_addresses_keeps_their_conversation_as_it_is(heard, conversations_env):
    addresses = [person_address(address, routes=("line-a",)) for address in (_FIRST, _SECOND, _THIRD)]
    conversations_env.seed_person(_seeded("p", *addresses))
    await _stand(person_thread_id("p"), mode="manual", locale="he")
    await _say(_THIRD, "/unlink")

    assert await _standing(_line(_THIRD)) == ("manual", "he")
    assert await _standing(person_thread_id("p")) == ("manual", "he")
    assert [await _standing(_line(address)) for address in (_FIRST, _SECOND)] == [(None, None)] * 2


async def test_an_unlink_of_a_released_conversation_leaves_no_override(heard):
    await _link(_FIRST, _SECOND)
    joined = await _own_thread(_FIRST)
    await _stand(joined, mode="agent")
    await _say(_SECOND, "/unlink")

    for thread_id in (_line(_FIRST), _line(_SECOND), joined):
        assert await _standing(thread_id) == (None, None)


async def test_a_refused_unlink_moves_nothing(heard):
    await _say(_FIRST, "hi")
    await _stand(_line(_FIRST), mode="manual", locale="he")
    assert "nothing to unlink" in await answer_of(await _say(_FIRST, "/unlink"))

    assert await _standing(_line(_FIRST)) == ("manual", "he")
