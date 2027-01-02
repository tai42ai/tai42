"""HTTP surface for pluggable-kind status — the authed introspection door.

- ``GET /api/system/kinds`` (AUTHED) — the live active/default/off state of every
  pluggable kind (identity, accounts, monitoring, storage, backend, channels,
  webhook verifiers, config, studio plugins), as computed by
  :func:`tai42_skeleton.app.kind_status.collect_kind_status`. Read-only; success
  bodies are ``{"data": [...]}``.

The route names installed plugins, so it is AUTHED and never pinned public. It is
a thin adapter over the :func:`list_system_kinds` operation; the operation logic
lives in ``tai42_skeleton.operations.system_kinds``.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.system_kinds import list_system_kinds as _list_system_kinds_op

#: The system-kinds family's door.
API_SYSTEM_KINDS_DOOR = DoorDeclaration(
    name="api:system-kinds",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(API_SYSTEM_KINDS_DOOR)

list_system_kinds = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_system_kinds_op),
    door=API_SYSTEM_KINDS_DOOR.name,
    path="/api/system/kinds",
    method="GET",
    authed=True,
    action="read",
)
