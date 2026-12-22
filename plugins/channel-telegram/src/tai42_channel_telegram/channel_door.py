"""The telegram channel's registered name and the door its outside party's requests enter through."""

from __future__ import annotations

from tai42_contract.conversations import channel_door

#: The name the channel registers under.
CHANNEL_NAME = "telegram"

#: The channel's door: ``channel:<name>``.
CHANNEL_DOOR_NAME = channel_door(CHANNEL_NAME)
