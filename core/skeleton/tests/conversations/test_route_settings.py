"""A conversation route's settings: its own values over the installation's, by route, by name and by thread."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.conversations import ChannelConversationRoute, Person, PersonAddress

from tai42_skeleton.conversations import cache as cache_module
from tai42_skeleton.conversations.route_settings import (
    RouteOwnSettings,
    named_route_settings,
    route_settings,
    thread_retention_ttl_seconds,
)
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.thread_ids import ThreadIdError

from .conftest import FakeManager, _api_route, _channel_route, serve_stores

_INSTALLATION = ConversationsSettings(
    answer_retention_ttl_seconds=1000,
    sync_wait_max_seconds=100,
    working_signal_max_seconds=100,
    max_outbound_chunks=10,
    pair_code_ttl_seconds=100,
    owed_greeting_ttl_seconds=100,
)


class _Persons:
    """Serves one person, by its own id and by the id of a person a link absorbed into it."""

    def __init__(self, person: Person | None) -> None:
        self._person = person

    async def get_by_id_or_survivor(self, person_id: str) -> Person | None:
        return self._person if person_id in {"p1", "p-absorbed"} else None


def _person(*route_names: str) -> Person:
    now = datetime.now(UTC)
    return Person(
        person_id="p1",
        target_kind="agent",
        target_name="echo",
        created_at=now,
        addresses=[
            PersonAddress(
                door="channel:twilio",
                routes=[name],
                our_identity=f"+1555000{index}",
                address=f"+100{index}",
                linked_at=now,
            )
            for index, name in enumerate(route_names)
        ],
    )


def _serve(monkeypatch: pytest.MonkeyPatch, *routes: Any, person: Person | None = None) -> FakeManager:
    manager = FakeManager(*routes)
    serve_stores(manager, persons=_Persons(person))
    monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: manager)
    return manager


@pytest.mark.parametrize("make_route", [_channel_route, _api_route])
@pytest.mark.parametrize("name", list(RouteOwnSettings.model_fields))
def test_a_route_s_own_value_wins_above_and_below_and_leaves_the_rest(name: str, make_route: Any) -> None:
    for own in (getattr(_INSTALLATION, name) + 1, getattr(_INSTALLATION, name) - 1):
        settings = route_settings(make_route(**{name: own}), _INSTALLATION)
        assert settings == _INSTALLATION.model_copy(update={name: own})


def test_a_route_with_no_own_value_and_no_route_take_the_installation_s() -> None:
    assert route_settings(_channel_route(), _INSTALLATION) == _INSTALLATION
    assert route_settings(None, _INSTALLATION) == _INSTALLATION


def test_a_route_s_zero_working_signal_is_a_set_value() -> None:
    route = _channel_route(working_signal_max_seconds=0)
    assert route_settings(route, _INSTALLATION).working_signal_max_seconds == 0


def test_the_route_row_holds_each_value_to_the_setting_s_constraints() -> None:
    row = ChannelConversationRoute.model_json_schema()["properties"]
    own = RouteOwnSettings.model_json_schema()["properties"]
    assert {name: row[name]["anyOf"] for name in own} == {name: own[name]["anyOf"] for name in own}


async def test_settings_by_name_are_the_standing_route_s(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _serve(monkeypatch, _channel_route("line", pair_code_ttl_seconds=7))
    assert (await named_route_settings(manager, "line", _INSTALLATION)).pair_code_ttl_seconds == 7
    assert await named_route_settings(manager, "gone", _INSTALLATION) == _INSTALLATION


async def test_a_route_keyed_thread_is_kept_by_its_route_s_retention(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _serve(monkeypatch, _channel_route("line", answer_retention_ttl_seconds=7), _api_route("chat"))
    assert await thread_retention_ttl_seconds(manager, "bridge:line:+1", _INSTALLATION) == 7
    assert await thread_retention_ttl_seconds(manager, "bridge:chat:+1", _INSTALLATION) == 1000
    assert await thread_retention_ttl_seconds(manager, "bridge:gone:+1", _INSTALLATION) == 1000


@pytest.mark.parametrize(
    ("line", "chat", "kept"),
    [(7, 9, 9), (9, 7, 9), (7, None, 1000), (None, 2000, 2000), (None, None, 1000)],
)
@pytest.mark.parametrize("person_id", ["p1", "p-absorbed"])
async def test_a_person_s_thread_is_kept_by_the_longest_retention_of_the_routes_it_spans(
    monkeypatch: pytest.MonkeyPatch, person_id: str, line: int | None, chat: int | None, kept: int
) -> None:
    manager = _serve(
        monkeypatch,
        _channel_route("line", answer_retention_ttl_seconds=line),
        _api_route("chat", answer_retention_ttl_seconds=chat),
        _api_route("unspanned", answer_retention_ttl_seconds=5000),
        person=_person("line", "chat"),
    )
    assert await thread_retention_ttl_seconds(manager, f"bridge:@person:{person_id}", _INSTALLATION) == kept


async def test_a_gone_route_adds_nothing_to_a_person_s_retention(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _serve(
        monkeypatch, _channel_route("line", answer_retention_ttl_seconds=7), person=_person("line", "gone")
    )
    assert await thread_retention_ttl_seconds(manager, "bridge:@person:p1", _INSTALLATION) == 7


async def test_a_route_whose_row_does_not_parse_takes_the_installation_s_and_says_so(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class _OneBrokenRow(FakeManager):
        async def get_route(self, route_name: str) -> Any:
            if route_name == "broken":
                raise ValueError("row of route 'broken' is not JSON")
            return await super().get_route(route_name)

    manager = _OneBrokenRow(_channel_route("line", answer_retention_ttl_seconds=7))
    serve_stores(manager, persons=_Persons(_person("line", "broken")))
    monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: manager)

    assert await named_route_settings(manager, "broken", _INSTALLATION) == _INSTALLATION
    assert await thread_retention_ttl_seconds(manager, "bridge:@person:p1", _INSTALLATION) == 7
    assert caplog.text.count("the row of route 'broken' does not parse") == 2


async def test_a_person_thread_with_no_person_or_no_standing_route_takes_the_installation_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _serve(monkeypatch, person=_person("gone", "gone-too"))
    assert await thread_retention_ttl_seconds(manager, "bridge:@person:p1", _INSTALLATION) == 1000
    assert await thread_retention_ttl_seconds(manager, "bridge:@person:p-unknown", _INSTALLATION) == 1000


async def test_an_id_outside_the_thread_grammar_is_refused() -> None:
    with pytest.raises(ThreadIdError):
        await thread_retention_ttl_seconds(FakeManager(), "thread-1", _INSTALLATION)
