"""HTTP surface for the channels feature — the authed catalog door the Studio admin surface consumes.

- ``GET /api/channels`` (AUTHED) — list the registered channels, each with its
  connector or its identity hint: the delivery media ``ask(channel=...)`` can currently
  resolve and a conversation route can name. Registration
  itself is import-only (a manifest ``channel_modules`` entry); this door is
  read-only. Success bodies are ``{"data": ...}``.

The route is a thin adapter over the :func:`list_channels` operation; the
operation logic lives in ``tai42_skeleton.operations.channels``.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.channels import list_channels as _list_channels_op
from tai42_skeleton.operations.decorator import operation_metadata_of

#: The channels family's door.
API_CHANNELS_DOOR = DoorDeclaration(
    name="api:channels",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(API_CHANNELS_DOOR)

list_channels = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_channels_op),
    door=API_CHANNELS_DOOR.name,
    path="/api/channels",
    method="GET",
    action="read",
)
