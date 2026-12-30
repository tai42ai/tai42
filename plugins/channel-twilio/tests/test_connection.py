"""The account of a send and of a request: served, refused or absent, by number and by the default connection."""

from __future__ import annotations

import pytest
from tai42_contract.channels import ChannelAddressError, ChannelDeliveryError
from tai42_kit.interactions import MediaIngestOwn

from tai42_channel_twilio.channel_door import status_callback_url
from tai42_channel_twilio.connection import default_number, receiving_account, sending_account

from .conftest import DEFAULT_CONNECTION_ID as DEFAULT_ID
from .conftest import DEFAULT_NUMBER

SECOND_ID = "00000000-0000-4000-8000-000000000002"
SECOND_NUMBER = "whatsapp:+15550000009"


@pytest.fixture
def second(connectors):
    """A second number, of another Twilio account."""
    return connectors.connect(SECOND_ID, SECOND_NUMBER, account_sid="AC2", auth_token="second-token")


async def test_a_given_sender_sends_with_its_own_connection(twilio_env, connectors, second):
    account = await sending_account(SECOND_NUMBER)

    assert (account.connection_id, account.number, account.account_sid) == (SECOND_ID, SECOND_NUMBER, "AC2")
    assert account.auth_token.get_secret_value() == "second-token"
    assert "second-token" not in repr(account)
    assert connectors.reads == [("resolve_by_account", SECOND_NUMBER)]


async def test_a_send_with_no_sender_uses_the_default_connection(twilio_env, connectors, second):
    account = await sending_account(None)

    assert (account.connection_id, account.number) == (DEFAULT_ID, DEFAULT_NUMBER)
    assert connectors.reads == [("resolve_by_id", DEFAULT_ID)]


@pytest.mark.parametrize("sender", [DEFAULT_NUMBER, None])
async def test_a_refused_connection_refuses_the_send_with_the_resolvers_text(twilio_env, connectors, sender):
    connectors.refuse(DEFAULT_ID, "alice's number needs a reconnect")
    with pytest.raises(ChannelAddressError, match=r"^alice's number needs a reconnect$") as refused:
        await sending_account(sender)
    assert refused.value.retryable is False


@pytest.mark.parametrize(("sender", "named"), [(DEFAULT_NUMBER, r"\+15550000001"), (None, DEFAULT_ID)])
async def test_a_send_with_no_connection_standing_is_refused_naming_it(twilio_env, connectors, sender, named):
    connectors.remove(DEFAULT_ID)
    with pytest.raises(ChannelAddressError, match=named):
        await sending_account(sender)


async def test_a_send_with_no_sender_and_no_default_connection_names_the_setting(no_twilio_env, connectors):
    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_TWILIO_DEFAULT_CONNECTION"):
        await sending_account(None)
    assert connectors.reads == []


async def test_a_request_to_a_served_number_finds_its_account(connectors, second):
    account = await receiving_account(SECOND_NUMBER)

    assert account is not None
    assert (account.connection_id, account.auth_token.get_secret_value()) == (SECOND_ID, "second-token")


async def test_an_account_carries_what_its_connection_sets_for_itself(connectors):
    connectors.connect(SECOND_ID, SECOND_NUMBER, settings={"media": {"max_image_bytes": 5}})

    account = await receiving_account(SECOND_NUMBER)

    assert account is not None
    assert account.settings.media == MediaIngestOwn.model_validate({"max_image_bytes": 5})


async def test_an_account_whose_connection_sets_nothing_leaves_each_value_unset(connectors):
    account = await receiving_account(DEFAULT_NUMBER)

    assert account is not None
    assert account.settings.media == MediaIngestOwn()


async def test_a_request_to_a_refused_number_finds_none_and_logs_why(connectors, caplog):
    connectors.refuse(DEFAULT_ID, "alice's number needs a reconnect")
    assert await receiving_account(DEFAULT_NUMBER) is None
    assert "alice's number needs a reconnect" in caplog.text


async def test_a_request_to_an_unconnected_number_finds_none_and_logs_it(connectors, caplog):
    assert await receiving_account("+15550000077") is None
    assert "no connection stands for +15550000077" in caplog.text


async def test_the_default_number_is_read_served_or_not(twilio_env, connectors, second):
    assert await default_number() == DEFAULT_NUMBER
    connectors.refuse(DEFAULT_ID, "alice's number needs a reconnect")
    assert await default_number() == DEFAULT_NUMBER
    assert connectors.reads == []


async def test_the_default_number_of_a_removed_connection_is_refused_naming_it(twilio_env, connectors, second):
    connectors.remove(DEFAULT_ID)
    with pytest.raises(ChannelAddressError, match=DEFAULT_ID):
        await default_number()


def test_the_status_address_names_the_number_url_encoded():
    door_url = "https://public.example/api/channels/twilio"
    assert status_callback_url(door_url, SECOND_NUMBER) == f"{door_url}/status/whatsapp%3A%2B15550000009"
