"""The channels' doors: their addresses, and a post at one as the service behind the channel makes it."""

from __future__ import annotations

from typing import Final
from urllib.parse import quote

import httpx

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.provider_stub import SignedInbound
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.account_channel import DOOR_SECRET, DOOR_SECRET_HEADER, AccountPost, DoorAnswer
from tai42_e2e_kinds.names import LINE_CHANNEL, TWO_WAY_CHANNEL

SLACK_INBOUND_PATH: Final = "/api/channels/slack/inbound"
SLACK_INTERACTIVE_PATH: Final = "/api/channels/slack/interactive"
TWILIO_INBOUND_PATH: Final = "/api/channels/twilio/inbound"
WHATSAPP_INBOUND_PATH: Final = "/api/channels/whatsapp/inbound"

#: The door of each fixture channel whose accounts are connections.
ACCOUNT_DOOR_PATH: Final[dict[str, str]] = {
    LINE_CHANNEL: "/api/channels/e2e-line/inbound",
    TWO_WAY_CHANNEL: "/api/channels/e2e-two-way/inbound",
}


def telegram_inbound_path(bot_id: str) -> str:
    """The door of the connected bot ``bot_id``."""
    return f"/api/channels/telegram/inbound/{bot_id}"


def twilio_status_path(number: str) -> str:
    """The door the statuses of the messages sent from ``number`` come to."""
    return f"/api/channels/twilio/status/{quote(number, safe='')}"


async def post_inbound(
    stack: TaiStack, path: str, inbound: SignedInbound, *, port: int | None = None
) -> httpx.Response:
    """The answer of the door at ``path`` on a replica, B where ``port`` is ``None``, to a vendor's signed request."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        return await client.post(
            f"{stack.origin(port or stack.port_b)}{path}", content=inbound.body, headers=inbound.headers
        )


async def telegram_status(stack: TaiStack, path: str, update: SignedInbound) -> str:
    """What the Telegram door at ``path`` made of ``update``, which it took in."""
    answer = await post_inbound(stack, path, update)
    assert answer.status_code == 200, answer.text
    return answer.json()["data"]["status"]


async def post_at_door(
    stack: TaiStack, port: int, channel: str, post: AccountPost, *, secret: str = DOOR_SECRET
) -> httpx.Response:
    """The answer of the fixture ``channel``'s door on the worker at ``port`` to ``post``, sent with ``secret``."""
    outside = ApiClient(stack.origin(port))
    return await outside.request_raw(
        "POST", ACCOUNT_DOOR_PATH[channel], json=post.model_dump(), headers={DOOR_SECRET_HEADER: secret}
    )


async def taken_at_door(stack: TaiStack, port: int, channel: str, post: AccountPost) -> DoorAnswer:
    """Where ``post`` ended at the fixture ``channel``'s door on the worker at ``port``, and the process that took
    it."""
    answer = await post_at_door(stack, port, channel, post)
    assert answer.status_code == 200, answer.text
    return DoorAnswer.model_validate(answer.json())


__all__ = [
    "ACCOUNT_DOOR_PATH",
    "SLACK_INBOUND_PATH",
    "SLACK_INTERACTIVE_PATH",
    "TWILIO_INBOUND_PATH",
    "WHATSAPP_INBOUND_PATH",
    "post_at_door",
    "post_inbound",
    "taken_at_door",
    "telegram_inbound_path",
    "telegram_status",
    "twilio_status_path",
]
