"""The bot a send goes out as, and the bot whose door an update came to, each read from its connection."""

from __future__ import annotations

import pytest
from tai42_contract.channels import ChannelAddressError
from tai42_kit.settings import reset_all_settings

from tai42_channel_telegram.connections import Bot, connection_settings, sending_bot, served_bot
from tai42_channel_telegram.settings import telegram_settings

from .conftest import _TOKEN, BOT_ID, CONNECTION_ID, StubConnectors

_OTHER_ID = "0b7e4b5e-1111-4a6b-9c55-000000000002"
_OTHER = Bot("222", "222:other-token")


@pytest.fixture(autouse=True)
def other_bot(connectors: StubConnectors) -> None:
    connectors.connect(_OTHER.id, _OTHER.token, _OTHER_ID)


async def test_a_send_with_an_identity_goes_as_that_accounts_bot(connectors: StubConnectors):
    assert await sending_bot("222") == _OTHER
    assert connectors.reads == [("account", "telegram", "222")]


async def test_a_send_with_no_identity_goes_as_the_default_connection(connectors: StubConnectors):
    assert await sending_bot(None) == Bot(BOT_ID, _TOKEN)
    assert connectors.reads == [("id", CONNECTION_ID)]


async def test_a_send_with_neither_names_the_setting(connectors: StubConnectors, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("CHANNEL_TELEGRAM_DEFAULT_CONNECTION")
    reset_all_settings()
    with pytest.raises(ChannelAddressError, match="CHANNEL_TELEGRAM_DEFAULT_CONNECTION") as excinfo:
        await sending_bot(None)
    assert excinfo.value.retryable is False
    assert connectors.reads == []


@pytest.mark.parametrize(("sender", "connection_id"), [("222", _OTHER_ID), (None, CONNECTION_ID)])
async def test_a_refused_connection_refuses_the_send_with_the_resolvers_text(
    connectors: StubConnectors, sender: str | None, connection_id: str
):
    connectors.refusals[connection_id] = "alice's Telegram connection must be reconnected"
    with pytest.raises(ChannelAddressError) as excinfo:
        await sending_bot(sender)
    assert str(excinfo.value) == "alice's Telegram connection must be reconnected"


async def test_an_identity_no_connection_holds_refuses_the_send():
    with pytest.raises(ChannelAddressError, match="333"):
        await sending_bot("333")


async def test_a_default_connection_that_does_not_stand_refuses_the_send(connectors: StubConnectors):
    del connectors.connections[CONNECTION_ID]
    with pytest.raises(ChannelAddressError, match=f"CHANNEL_TELEGRAM_DEFAULT_CONNECTION.*{CONNECTION_ID}"):
        await sending_bot(None)


async def test_the_door_reads_the_bot_of_its_path(connectors: StubConnectors):
    assert await served_bot("222") == _OTHER
    assert connectors.reads == [("account", "telegram", "222")]


async def test_the_door_reads_none_where_no_connection_serves_the_bot(connectors: StubConnectors):
    assert await served_bot("333") is None
    connectors.refusals[_OTHER_ID] = "alice's Telegram connection must be reconnected"
    assert await served_bot("222") is None


async def test_every_read_asks_the_resolver_again(connectors: StubConnectors):
    await sending_bot("222")
    connectors.connect("222", "222:new-token", _OTHER_ID)
    assert await sending_bot("222") == Bot("222", "222:new-token")


async def test_a_bot_with_no_settings_of_its_own_has_the_installations():
    bot = await sending_bot(None)
    assert connection_settings(bot) == telegram_settings()
    assert bot.settings.media.model_dump(exclude_none=True) == {}


async def test_a_bots_own_settings_come_with_it_on_a_send_and_at_its_door(connectors: StubConnectors):
    own = {"option_tap_ttl_seconds": 60, "media": {"max_image_bytes": 10, "image_mime_allowlist": ["image/png"]}}
    connectors.connect(_OTHER.id, _OTHER.token, _OTHER_ID, settings=own)
    served = await served_bot("222")
    assert served is not None
    assert await sending_bot("222") == served
    assert connection_settings(served) == telegram_settings().model_copy(update={"option_tap_ttl_seconds": 60})
    assert served.settings.media.model_dump(exclude_none=True) == {
        "max_image_bytes": 10,
        "image_mime_allowlist": frozenset({"image/png"}),
    }


async def test_a_bot_that_sets_its_media_alone_keeps_the_installations_tap_time(connectors: StubConnectors):
    connectors.connect(_OTHER.id, _OTHER.token, _OTHER_ID, settings={"media": {"max_image_bytes": 10}})
    assert connection_settings(await sending_bot("222")) == telegram_settings()
