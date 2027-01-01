"""The routes, wiring and readers the pairing tests drive turns through: an ``assistant`` tool
target that echoes the message, a second tool target ``pinger``, and the link code a ``/link`` turn mints."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from tai42_contract.conversations import (
    ApiConversationRoute,
    ChannelConversationRoute,
    ConversationTargetKind,
    Person,
    TargetConversationConfig,
)
from tai42_contract.template import TemplatedText

from tai42_skeleton.conversations.persons import ConversationPersonStore, PairingTarget
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import intake as intake_module

from .conftest import FakeChannel, FakeManager, _FakeTools, _settle, _store, _wire_tool, echo, person_address
from .conftest import _wire as wire_conversation
from .fake_record_redis import FakeRecordRedis

LINK_CODE_RE = re.compile(r"LINK-[A-Z0-9]{8}")

ASSISTANT_TARGET = PairingTarget(target_kind="tool", target_name="assistant")

TOOL_TARGET = PairingTarget(target_kind="tool", target_name="pinger")


def pairing_channel_route(
    route_name: str = "line-a", channel: str = "twilio", our_identity: str = "+15550001111", **own: Any
) -> ChannelConversationRoute:
    """The ``assistant`` target's channel route; ``own`` holds its own values over the installation's settings."""
    return ChannelConversationRoute(
        owner="svc",
        route_name=route_name,
        door=f"channel:{channel}",
        target_kind="tool",
        target_name="assistant",
        runs_as="svc",
        our_identity=our_identity,
        runs_as_fingerprint="fp-1",
        **own,
    )


def pairing_api_route(route_name: str = "chat"):
    return ApiConversationRoute(
        owner="svc",
        route_name=route_name,
        door="api:conversations-messages",
        target_kind="tool",
        target_name="assistant",
        runs_as="svc",
        callback_url="https://cb.example/x",
        callback_secret="sec-1",
        runs_as_fingerprint="fp-1",
    )


def pairing_tool_route(
    route_name: str = "tool-line",
    our_identity: str = "+15550001111",
    *,
    start_expr: str | None = None,
):
    return ChannelConversationRoute(
        owner="svc",
        route_name=route_name,
        door="channel:twilio",
        target_kind="tool",
        target_name="pinger",
        start_expr=TemplatedText(content=start_expr) if start_expr is not None else None,
        runs_as="svc",
        our_identity=our_identity,
        runs_as_fingerprint="fp-1",
    )


def wire_pairing(
    monkeypatch, manager: FakeManager, channel: FakeChannel | None = None, tool: Callable[[dict], object] = echo
) -> _FakeTools:
    """Wire a turn as ``wire_conversation`` does, ``tool`` answering every dispatch; the tool registry."""
    wire_conversation(monkeypatch, manager, channel)
    return _wire_tool(monkeypatch, tool)


def seed_target_config(
    fake: FakeRecordRedis,
    *,
    target_kind: ConversationTargetKind = "tool",
    target_name: str = "assistant",
    multichannel: bool = True,
    greeting_template: str | None = None,
) -> None:
    config = TargetConversationConfig(
        target_kind=target_kind, target_name=target_name, multichannel=multichannel, greeting_template=greeting_template
    )
    fake.seed_target_config(config)


def person_store() -> ConversationPersonStore:
    return ConversationPersonStore(ConversationsSettings())


def seed_linked_person(
    fake: FakeRecordRedis, target: PairingTarget, person_id: str, *addresses: str, age_days: int = 0
) -> Person:
    """A standing person of ``target`` linked over ``addresses`` of the ``line`` route, made ``age_days`` ago."""
    person = Person(
        person_id=person_id,
        target_kind=target.target_kind,
        target_name=target.target_name,
        created_at=datetime.now(UTC) - timedelta(days=age_days),
        addresses=[person_address(address) for address in addresses],
    )
    fake.seed_person(person)
    return person


async def answer_of(message_id: str) -> str:
    """The answer the recipient of ``message_id``'s record is sent."""
    record = await _store().get_record(message_id)
    assert record is not None
    answer, _ = record.delivered_answer()
    assert answer is not None
    return answer


async def mint_via_link(monkeypatch, fake, route, *, address="+15550002222", provider="PID-L") -> str:
    """The link code a ``/link`` turn from ``address`` on ``route`` answers with."""
    channel = FakeChannel()
    wire_pairing(monkeypatch, FakeManager(route), channel)
    mid = await intake_module.accept(
        "twilio",
        route.our_identity,
        address,
        address,
        "/link",
        provider,
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    answer = await answer_of(mid)
    match = LINK_CODE_RE.search(answer)
    assert match is not None, answer
    return match.group(0)
