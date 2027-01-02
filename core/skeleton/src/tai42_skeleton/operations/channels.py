"""Channels operations — the authed catalog read.

``list_channels`` returns the registered channels, each with its connector or its
identity hint: the delivery media ``ask(channel=...)`` can resolve and the
channels a conversation route can name. Registration is import-only (a manifest
``channel_modules`` entry); this operation is read-only.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.app import tai42_app

from tai42_skeleton.channels.registry import declared_identity_hint
from tai42_skeleton.conversations.route_writes import channel_connector_id
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.response_models.channels import ChannelListing


@operation(summary="List registered channels", tags=["channels"], response_model=ChannelListing)
async def list_channels() -> dict:
    """The registered channels, sorted by name, for ``ask(channel=...)`` and route authoring.

    A channel with a ``connector_id`` has its accounts connected: a route on it names one of that
    connector's connections in ``connection_id``. On any other channel a route types its
    ``our_identity``, and ``identity_hint`` says what to type (``None`` when the channel declares none).
    """
    return {"channels": [_channel_entry(name) for name in tai42_app.channels.names()]}


def _channel_entry(name: str) -> dict[str, Any]:
    connector_id = channel_connector_id(name)
    hint = declared_identity_hint(name, tai42_app.channels.get(name)) if connector_id is None else None
    return {"name": name, "connector_id": connector_id, "identity_hint": hint}
