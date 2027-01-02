"""HTTP route for the extension surface — ``GET /api/extensions``.

One AUTHED door: the flat list of every registered extension for the UI's
extension picker. Each item is ``{"name": str, "kind": str, "multiple": bool,
"config_schema": object | null}``: the kind as its lowercase enum value, whether
more than one extension of that kind may sit in one combo, and the JSON Schema of
the settings the extension binds as ``config`` (``null`` when it takes none).

The route is a thin adapter over the :func:`list_extensions` operation; the
operation logic lives in ``tai42_skeleton.operations.extensions``. Success bodies
are ``{"data": ...}``; failures are ``{"error": "<message>"}``.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.extensions import list_extensions as _list_extensions_op

#: The extensions family's door.
API_EXTENSIONS_DOOR = DoorDeclaration(
    name="api:extensions",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(API_EXTENSIONS_DOOR)

list_extensions = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_extensions_op),
    door=API_EXTENSIONS_DOOR.name,
    path="/api/extensions",
    method="GET",
    action="read",
)
