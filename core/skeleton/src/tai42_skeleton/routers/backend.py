"""HTTP surface for backend identity + the fleet doors (all AUTHED).

- ``GET /api/backend`` — backend identity (or ``present: false``, 200, so the UI
  can render the empty state without treating it as an error).
- ``GET /api/fleet/workers`` — the live worker fleet from the bus presence census.
- ``POST /api/fleet/reload-config`` — soft-restart all (or ``targets``) workers.

``list_workers`` carries no try/except: a presence-store failure must surface as a
500, never an empty ``[]``. The reload door applies locally then broadcasts and
embeds the per-worker fleet report; a failed LOCAL apply re-surfaces as a 500 with
the report attached, while a sibling that fails/goes missing is reported in the
embedded fleet report (and logged), never raised.

All three doors are thin adapters over operations in
``tai42_skeleton.operations.backend``. The reload ``targets`` list is a body input the
route validates itself with typed 400s, so it is parsed here at the HTTP edge
rather than by the adapter's plain request-model parse. Success bodies are
``{"data": ...}``; failures are ``{"error": "<message>"}``.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import read_json_object, register_operation_route
from tai42_skeleton.operations.backend import backend_info as _backend_info_op
from tai42_skeleton.operations.backend import fleet_reload_config as _fleet_reload_config_op
from tai42_skeleton.operations.backend import list_workers as _list_workers_op
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError

#: The backend family's door.
API_BACKEND_DOOR = DoorDeclaration(
    name="api:backend",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(API_BACKEND_DOOR)

backend_info = register_operation_route(
    tai42_app,
    operation_metadata_of(_backend_info_op),
    door=API_BACKEND_DOOR.name,
    path="/api/backend",
    method="GET",
    action="read",
)

list_workers = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_workers_op),
    door=API_BACKEND_DOOR.name,
    path="/api/fleet/workers",
    method="GET",
    action="read",
)


async def _reload_targets(request: Request) -> dict[str, Any]:
    """Parse the reload-config body into the operation's flat ``targets`` argument.

    Rejects a malformed body / non-string-list targets with a loud 400 before the operation
    runs.
    """
    body = await read_json_object(request)
    targets = body.get("targets")
    if targets is not None and (not isinstance(targets, list) or not all(isinstance(t, str) for t in targets)):
        raise BadRequestError("'targets' must be a list of worker names") from None
    return {"targets": targets}


reload_config = register_operation_route(
    tai42_app,
    operation_metadata_of(_fleet_reload_config_op),
    door=API_BACKEND_DOOR.name,
    path="/api/fleet/reload-config",
    method="POST",
    context_extractor=_reload_targets,
    action="fenced",
)
