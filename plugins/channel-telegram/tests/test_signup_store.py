"""The sign-up tickets: one per page, tied to a chat and then to a bot, none outliving its ten minutes."""

from __future__ import annotations

import re

from tai42_channel_telegram.signup_store import (
    SignupTicket,
    open_ticket,
    read_ticket,
    record_created_bot,
    start_in_chat,
)

_TICKET_KEY = "channel:telegram:signup:"
_CHAT_KEY = "channel:telegram:signup-chat:555"


async def test_a_ticket_fits_a_deep_link_and_stands_ten_minutes(fake_redis):
    ticket = await open_ticket("acme_manager_bot")
    assert re.fullmatch(r"[A-Za-z0-9_-]{22}", ticket)
    assert await open_ticket("acme_manager_bot") != ticket
    assert fake_redis.ttls[_TICKET_KEY + ticket] == 600
    assert await read_ticket(ticket) == SignupTicket(manager_username="acme_manager_bot")


async def test_the_chat_then_the_bot_are_written_onto_the_ticket(fake_redis):
    ticket = await open_ticket("acme_manager_bot")
    assert await start_in_chat(ticket, 555)
    assert fake_redis.store[_CHAT_KEY] == ticket
    assert fake_redis.ttls[_CHAT_KEY] == 600
    assert await record_created_bot(555, "222", "alice_bot")
    assert await read_ticket(ticket) == SignupTicket(
        manager_username="acme_manager_bot", chat_id=555, bot_id="222", username="alice_bot"
    )


async def test_a_write_leaves_the_tickets_end_where_it_was(fake_redis):
    ticket = await open_ticket("acme_manager_bot")
    fake_redis.ttls[_TICKET_KEY + ticket] = 17
    await start_in_chat(ticket, 555)
    await record_created_bot(555, "222", "alice_bot")
    assert fake_redis.ttls[_TICKET_KEY + ticket] == 17


async def test_a_chat_holds_the_ticket_it_was_last_opened_with(fake_redis):
    first, second = await open_ticket("acme_manager_bot"), await open_ticket("acme_manager_bot")
    await start_in_chat(first, 555)
    await start_in_chat(second, 555)
    await record_created_bot(555, "222", "alice_bot")
    opened, created = await read_ticket(first), await read_ticket(second)
    assert opened is not None
    assert opened.bot_id is None
    assert created is not None
    assert created.bot_id == "222"


async def test_a_ticket_that_is_gone_takes_no_write(fake_redis):
    assert await read_ticket("gone") is None
    assert not await start_in_chat("gone", 555)
    assert fake_redis.store == {}

    ticket = await open_ticket("acme_manager_bot")
    await start_in_chat(ticket, 555)
    await fake_redis.delete(_TICKET_KEY + ticket)
    assert not await record_created_bot(555, "222", "alice_bot")
    assert await read_ticket(ticket) is None


async def test_a_ticket_that_ends_while_it_is_written_stays_gone(fake_redis, monkeypatch):
    ticket = await open_ticket("acme_manager_bot")
    read = fake_redis.get

    async def read_then_end(key: str) -> str | None:
        value = await read(key)
        await fake_redis.delete(key)
        return value

    monkeypatch.setattr(fake_redis, "get", read_then_end)
    assert not await start_in_chat(ticket, 555)
    assert fake_redis.store == {}


async def test_a_chat_with_no_ticket_records_no_bot(fake_redis):
    assert not await record_created_bot(555, "222", "alice_bot")
    assert fake_redis.store == {}
