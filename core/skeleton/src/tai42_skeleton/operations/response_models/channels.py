"""Response models for the channels operations."""

from __future__ import annotations

from pydantic import BaseModel


class ChannelEntry(BaseModel):
    """One registered channel, and how a conversation route on it names its account.

    ``connector_id`` is the connector whose connection the route names, ``null`` on a channel whose
    routes type ``our_identity``; ``identity_hint`` is what to type there, given on such a channel alone.
    """

    name: str
    connector_id: str | None
    identity_hint: str | None


class ChannelListing(BaseModel):
    """The registered channels, sorted by name."""

    channels: list[ChannelEntry]
