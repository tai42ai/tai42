"""One line of a channel, its route's reply texts and the languages its conversations stated."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.conversations import ChannelConversationRoute, ConversationRoute
from tests._fakes.stated_languages import StatedLanguages
from tests._fakes.target_configs import NoTargetConfigs

from tai42_skeleton.conversations import cache as conversations_cache
from tai42_skeleton.conversations.thread_ids import route_thread_id


class _SentQuestions(StatedLanguages):
    """The languages runs stated, beside the send record of each question sent."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: dict[str, SimpleNamespace] = {}

    async def ask_send_record(self, interaction_id: str) -> tuple[str | None, SimpleNamespace | None]:
        record = self.sent.get(interaction_id)
        return (None, None) if record is None else ("m1", record)


class WordedLine:
    """A durable conversations manager over one route; ``reads`` counts the readings of its routing table."""

    durable = True
    target_configs = NoTargetConfigs()

    def __init__(self, route: ConversationRoute) -> None:
        self.route = route
        self.records = _SentQuestions()
        self.reads = 0

    def speaks(self, address: str, locale: str) -> None:
        """Hold ``locale`` as the language of the conversation ``address`` has on the line."""
        self.records.by_thread[route_thread_id(self.route.route_name, address)] = locale

    def sent(self, interaction_id: str, address: str) -> None:
        """Hold the send record of the question ``interaction_id``, sent to ``address`` from the line."""
        self.records.sent[interaction_id] = SimpleNamespace(
            door=self.route.door, our_identity="op-1", client_address=address
        )

    async def list_routes(self) -> tuple[dict[str, ConversationRoute], int]:
        self.reads += 1
        return {self.route.route_name: self.route}, 0

    async def get_route(self, name: str) -> ConversationRoute | None:
        return self.route if name == self.route.route_name else None


def serve_worded_line(monkeypatch: pytest.MonkeyPatch, **reply_texts: dict[str, Any]) -> WordedLine:
    """Serve the route ``line-a`` of ``fakechan`` at ``op-1``, in German where a conversation stated nothing."""
    route = ChannelConversationRoute.model_validate(
        {
            "owner": "svc",
            "route_name": "line-a",
            "door": "channel:fakechan",
            "target_kind": "agent",
            "target_name": "assistant",
            "our_identity": "op-1",
            "reply_texts": reply_texts or None,
            "locale": "de",
        }
    )
    line = WordedLine(route)
    monkeypatch.setattr(conversations_cache, "get_conversations_manager", lambda: line)
    return line
