"""The sign-up tickets: what ties the page a person opened to the chat they create the bot in.

- ``signup:<ticket>`` — the ticket, from the page's render to its end ten minutes later.
- ``signup-chat:<chat id>`` — the ticket the chat was last opened with.
"""

from __future__ import annotations

import secrets

from pydantic import BaseModel, ConfigDict
from tai42_kit.clients.redis_text import redis_key_text

from tai42_channel_telegram.correlation import redis_ctx

_TICKET_PREFIX = "channel:telegram:signup:"
_CHAT_PREFIX = "channel:telegram:signup-chat:"
_LIFETIME_SECONDS = 600


class SignupTicket(BaseModel):
    """One sign-up: the manager bot it runs through, the chat that opened it and the bot created there."""

    model_config = ConfigDict(frozen=True)

    manager_username: str
    chat_id: int | None = None
    bot_id: str | None = None
    username: str | None = None


async def open_ticket(manager_username: str) -> str:
    """Mint a ticket through the manager bot ``manager_username``."""
    ticket = secrets.token_urlsafe(16)
    async with redis_ctx() as r:
        record = SignupTicket(manager_username=manager_username)
        await r.set(f"{_TICKET_PREFIX}{ticket}", record.model_dump_json(), ex=_LIFETIME_SECONDS)
    return ticket


async def read_ticket(ticket: str) -> SignupTicket | None:
    """What ``ticket`` holds, or ``None`` where it stands no more."""
    async with redis_ctx() as r:
        raw = await redis_key_text(r, f"{_TICKET_PREFIX}{ticket}")
    return None if raw is None else SignupTicket.model_validate_json(raw)


async def start_in_chat(ticket: str, chat_id: int) -> bool:
    """Tie ``ticket`` to the chat that opened it, over the chat's earlier one; ``False`` where it stands no more."""
    if not await _write(ticket, {"chat_id": chat_id}):
        return False
    async with redis_ctx() as r:
        await r.set(f"{_CHAT_PREFIX}{chat_id}", ticket, ex=_LIFETIME_SECONDS)
    return True


async def record_created_bot(chat_id: int, bot_id: str, username: str) -> bool:
    """Write the bot created in the chat onto the chat's ticket; ``False`` where the chat has none standing."""
    async with redis_ctx() as r:
        ticket = await redis_key_text(r, f"{_CHAT_PREFIX}{chat_id}")
    return ticket is not None and await _write(ticket, {"bot_id": bot_id, "username": username})


async def _write(ticket: str, facts: dict[str, object]) -> bool:
    record = await read_ticket(ticket)
    if record is None:
        return False
    async with redis_ctx() as r:
        # Written only over a standing ticket and to its own end, so no write prolongs or revives one.
        written = await r.set(
            f"{_TICKET_PREFIX}{ticket}", record.model_copy(update=facts).model_dump_json(), xx=True, keepttl=True
        )
    return written is not None
