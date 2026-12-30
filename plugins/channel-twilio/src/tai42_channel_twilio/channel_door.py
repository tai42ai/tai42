"""The twilio channel's registered name, its connector and the addresses its outside party's requests enter through."""

from __future__ import annotations

from urllib.parse import quote

from tai42_contract.conversations import channel_door

#: The name the channel registers under.
CHANNEL_NAME = "twilio"

#: The channel's door: ``channel:<name>``.
CHANNEL_DOOR_NAME = channel_door(CHANNEL_NAME)

#: The connector whose connections are the channel's numbers.
CONNECTOR_ID = "twilio"

#: The delivery-status route, before the number it is for.
STATUS_PATH = "/status"


def status_callback_url(door_url: str, number: str) -> str:
    """The address Twilio posts the status of ``number``'s messages to, under the channel's public ``door_url``."""
    return f"{door_url}{STATUS_PATH}/{quote(number, safe='')}"
