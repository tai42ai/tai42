"""An emoji put on a participant's message, over the recording channel.

The reaction route, a tool target's turn and ``tai conversations react`` each hand the channel the record's participant
message, address and identity; the thread holds no record of it. Refused, with the channel handed nothing: a channel
without message reactions, a message with no medium message, an unknown route, a message the route does not hold, and a
route that answers as another account now. An emoji the channel does not take is refused in the channel's words.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.api_routes import api_route, route_message
from tai42_e2e.channel_recordings import (
    CHANNEL_ACT_DEADLINE,
    channel_acts,
    post_channel_message,
    recording_route,
    wait_channel_acts,
)
from tai42_e2e.echo_routes import ECHO_START, ECHO_TOOL, echo_route_body
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.seeding import SeededKey
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_refusal, cli_text, run_tai
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.recording_channel_names import RECORDING_CHANNEL, RECORDING_PLAIN_CHANNEL, REFUSED_EMOJI

pytestmark = pytest.mark.needs("kind:channels:recording", "probe-tools", "store:redis", "setting:conversations:redis")

_EMOJI = "👍"
_REACTION_TOOL = "send_conversation_reaction"
#: The reaction tool's arguments out of the turn's payload: the message's own words are the emoji.
_REACTION_START = "{route_name: .route, message_id: .turn.id, emoji: .message}"
_REFUSED_EMOJI_WORDS = f"no emoji {REFUSED_EMOJI!r} on this channel"


@dataclass(frozen=True)
class _Taken:
    """A participant's message taken in on a person's route: the person's key and client, the route and the record."""

    key: SeededKey
    api: ApiClient
    route: str
    record: dict[str, Any]

    @property
    def message_id(self) -> str:
        return self.record["message_id"]

    @property
    def sender(self) -> str:
        return self.record["client_address"]

    def reacted(self, emoji: str, *, refused: bool = False) -> dict[str, Any]:
        """The act the channel records for ``emoji`` put on this message."""
        return {
            "act": "react",
            "sender_identity": self.record["our_identity"],
            "medium_message_id": self.record["inbound_message_id"],
            "emoji": emoji,
            "refused": refused,
        }


def _path(route: str, message_id: str) -> str:
    return f"/api/conversations/{route}/messages/{message_id}/reaction"


async def _refused(api: ApiClient, route: str, message_id: str, emoji: str = _EMOJI) -> tuple[int, str]:
    """The status and the words the reaction route refuses ``emoji`` with."""
    return await refusal_of(api, "POST", _path(route, message_id), json={"emoji": emoji})


async def _taken_record(api: ApiClient, route: str, text: str) -> dict[str, Any]:
    """The record of the one message ``text`` on ``route``, once it is written."""

    async def written() -> dict[str, Any] | None:
        found = (await api.get(f"/api/conversations/{route}/messages/search?q={text}"))["items"]
        return found[0] if found else None

    return await wait_for_async(written, deadline=CHANNEL_ACT_DEADLINE, message=f"no record of {text!r} on {route}")


@asynccontextmanager
async def _taken_message(
    stack: TaiStack, uniq: Callable[[str], str], *, channel: str = RECORDING_CHANNEL
) -> AsyncIterator[_Taken]:
    """A participant's message taken in and answered on a person's echo route on ``channel``."""
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    identity, sender, text = uniq("line"), uniq("sender"), uniq("hello")
    async with recording_route(
        api,
        uniq("reaction-route").replace("_", "-"),
        channel=channel,
        our_identity=identity,
        target_kind="tool",
        target_name=ECHO_TOOL,
        runs_as=key.key_id,
        start_expr={"content": ECHO_START},
    ) as route:
        await post_channel_message(stack, channel, our_identity=identity, client_address=sender, text=text)
        await wait_channel_acts(stack, sender, "notify")
        yield _Taken(key, api, route, await _taken_record(api, route, text))


async def test_the_route_puts_the_emoji_on_the_participant_s_message_and_the_thread_holds_no_record_of_it(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    async with _taken_message(session_routes_stack, uniq) as taken:
        assert taken.record["inbound_message_id"]

        answer = await taken.api.post(_path(taken.route, taken.message_id), json={"emoji": _EMOJI})

        assert answer == {"reacted": True}
        assert channel_acts(session_routes_stack, taken.sender, "react") == [taken.reacted(_EMOJI)]
        (thread,) = (await taken.api.get(f"/api/conversations/{taken.route}/threads"))["items"]
        assert thread["message_count"] == 1


async def test_a_tool_target_s_turn_puts_the_emoji_on_the_message_it_runs_for(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = session_routes_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    identity, sender, emoji = uniq("line"), uniq("sender"), uniq("emoji")
    async with recording_route(
        api,
        uniq("reaction-tool-route").replace("_", "-"),
        channel=RECORDING_CHANNEL,
        our_identity=identity,
        target_kind="tool",
        target_name=_REACTION_TOOL,
        runs_as=key.key_id,
        start_expr={"content": _REACTION_START},
        reply_expr={"content": '"reacted: \\(.reacted)"'},
    ) as route:
        await post_channel_message(stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text=emoji)
        (reply,) = await wait_channel_acts(stack, sender, "notify")
        taken = _Taken(key, api, route, await _taken_record(api, route, emoji))

    assert reply["message"] == "reacted: true"
    assert channel_acts(stack, sender, "react") == [taken.reacted(emoji)]


async def test_the_command_puts_the_emoji_and_prints_a_refusal_s_words(
    session_routes_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    origin = session_routes_stack.base_url()
    async with _taken_message(session_routes_stack, uniq) as taken:
        command = ("conversations", "react", taken.route, taken.message_id)

        put = run_tai(origin, taken.key.token, tmp_path, *command, _EMOJI, json_flag=False)
        refused = run_tai(origin, taken.key.token, tmp_path, *command, REFUSED_EMOJI, json_flag=False)

        assert cli_text(put) == "reacted\n"
        assert cli_refusal(refused, 400) == _REFUSED_EMOJI_WORDS
        assert channel_acts(session_routes_stack, taken.sender, "react") == [
            taken.reacted(_EMOJI),
            taken.reacted(REFUSED_EMOJI, refused=True),
        ]


async def test_an_emoji_the_channel_does_not_take_is_refused_400_in_its_words(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    async with _taken_message(session_routes_stack, uniq) as taken:
        refused = await _refused(taken.api, taken.route, taken.message_id, REFUSED_EMOJI)

        assert refused == (400, _REFUSED_EMOJI_WORDS)
        assert channel_acts(session_routes_stack, taken.sender, "react") == [taken.reacted(REFUSED_EMOJI, refused=True)]


async def test_a_channel_without_message_reactions_is_refused_501(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    async with _taken_message(session_routes_stack, uniq, channel=RECORDING_PLAIN_CHANNEL) as taken:
        refused = await _refused(taken.api, taken.route, taken.message_id)

        assert refused == (501, f"channel {RECORDING_PLAIN_CHANNEL!r} does not support message reactions")
        assert channel_acts(session_routes_stack, taken.sender, "react") == []


async def test_a_message_with_no_medium_message_is_refused_400(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(session_routes_stack, uniq)
    api = key.api(session_routes_stack.base_url())
    route = uniq("reaction-api-route").replace("_", "-")
    await api_route(api, route, "tool", ECHO_TOOL, key.key_id, start_expr={"content": ECHO_START})
    message_id = (await route_message(api, route, uniq("user"), "hello", wait_seconds=0))["message_id"]

    refused = await _refused(api, route, message_id)

    assert refused == (400, f"message {message_id!r} has no medium message to react to")


async def test_an_unknown_route_and_another_route_s_message_are_refused_404(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    async with _taken_message(session_routes_stack, uniq) as taken:
        other = uniq("reaction-other-route").replace("_", "-")
        await api_route(taken.api, other, "tool", ECHO_TOOL, taken.key.key_id, start_expr={"content": ECHO_START})

        for route, message_id in (
            (uniq("no-route").replace("_", "-"), taken.message_id),
            (other, taken.message_id),
            (taken.route, uniq("no-message")),
        ):
            status, _words = await _refused(taken.api, route, message_id)
            assert status == 404, (route, message_id)
        assert channel_acts(session_routes_stack, taken.sender, "react") == []


async def test_a_route_that_answers_as_another_account_now_is_refused_502(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    async with _taken_message(session_routes_stack, uniq) as taken:
        moved = echo_route_body(channel=RECORDING_CHANNEL, runs_as=taken.key.key_id, our_identity=uniq("line"))
        await taken.api.post(f"/api/conversations/{taken.route}", json=moved)

        status, _words = await _refused(taken.api, taken.route, taken.message_id)

        assert status == 502
        assert channel_acts(session_routes_stack, taken.sender, "react") == []
