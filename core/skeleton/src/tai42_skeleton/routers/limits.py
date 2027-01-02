"""The limits doors: ``GET /api/me/limits``, and the administrator's ``GET``/``PUT /api/limits/{person}``.

``GET /api/me/limits`` is the caller's own read, reached by any authenticated identity;
the two ``/api/limits/{person}`` doors are admin-only ``fenced``. Thin adapters over
:mod:`tai42_skeleton.operations.limits.doors`; the write's body is forwarded as sent, so a field's
absence (unchanged) is told apart from a present ``null`` (clear), and the operation checks it.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import read_json_object, register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.limits.doors import get_my_limits as _get_my_limits_op
from tai42_skeleton.operations.limits.doors import get_person_limits as _get_person_limits_op
from tai42_skeleton.operations.limits.doors import set_person_limits as _set_person_limits_op

#: The limits family's door.
API_LIMITS_DOOR = DoorDeclaration(
    name="api:limits",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page="members",
    owner=__name__,
)
register_door(API_LIMITS_DOOR)


async def _extract_patch(request: Request) -> dict[str, Any]:
    return {"patch": await read_json_object(request)}


get_my_limits = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_my_limits_op),
    door=API_LIMITS_DOOR.name,
    path="/api/me/limits",
    method="GET",
    action="read",
    self_service=True,
    any_authenticated=True,
)

get_person_limits = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_person_limits_op),
    door=API_LIMITS_DOOR.name,
    path="/api/limits/{person}",
    method="GET",
    action="fenced",
)

set_person_limits = register_operation_route(
    tai42_app,
    operation_metadata_of(_set_person_limits_op),
    door=API_LIMITS_DOOR.name,
    path="/api/limits/{person}",
    method="PUT",
    context_extractor=_extract_patch,
    action="fenced",
)

# A person's id may hold a slash: these doors match on the raw path, so an encoded ``%2F``
# stays inside its one segment.
tai42_app.http.use_raw_path_key("/api/limits/{person}")
