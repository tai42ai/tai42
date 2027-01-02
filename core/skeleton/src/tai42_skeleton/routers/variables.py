"""The variables' HTTP surface (AUTHED), thin adapters over ``tai42_skeleton.operations.variables``.

- ``GET /api/variables``                 — the ones in the caller's reach.
- ``GET /api/variables/{name}``          — one of them.
- ``POST /api/variables``                — make one, the caller's own.
- ``PUT /api/variables/{name}``          — replace one's value, its owner's act.
- ``DELETE /api/variables/{name}``       — delete one, its owner's act.
- ``POST /api/variables/{name}/share``   — share one, its owner's act.
- ``POST /api/variables/{name}/unshare`` — return one to private, its owner's act.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import read_json_object, register_operation_route, validate_body
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.variables import VariableCreate, VariableReplace
from tai42_skeleton.operations.variables import create_variable as _create_variable_op
from tai42_skeleton.operations.variables import delete_variable as _delete_variable_op
from tai42_skeleton.operations.variables import get_variable as _get_variable_op
from tai42_skeleton.operations.variables import list_variables as _list_variables_op
from tai42_skeleton.operations.variables import replace_variable as _replace_variable_op
from tai42_skeleton.operations.variables import share_variable as _share_variable_op
from tai42_skeleton.operations.variables import unshare_variable as _unshare_variable_op

#: The variables family's door.
API_VARIABLES_DOOR = DoorDeclaration(
    name="api:variables",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page="variables",
    owner=__name__,
)
register_door(API_VARIABLES_DOOR)


async def _extract_create(request: Request) -> dict[str, Any]:
    return dict(validate_body(VariableCreate, await read_json_object(request), "variable"))


async def _extract_replace(request: Request) -> dict[str, Any]:
    body = validate_body(VariableReplace, await read_json_object(request), "variable")
    return {"name": request.path_params["name"], "value": body.value}


list_variables = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_variables_op),
    door=API_VARIABLES_DOOR.name,
    path="/api/variables",
    method="GET",
    action="read",
)

get_variable = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_variable_op),
    door=API_VARIABLES_DOOR.name,
    path="/api/variables/{name}",
    method="GET",
    action="read",
)

create_variable = register_operation_route(
    tai42_app,
    operation_metadata_of(_create_variable_op),
    door=API_VARIABLES_DOOR.name,
    path="/api/variables",
    method="POST",
    context_extractor=_extract_create,
    action="write",
)

replace_variable = register_operation_route(
    tai42_app,
    operation_metadata_of(_replace_variable_op),
    door=API_VARIABLES_DOOR.name,
    path="/api/variables/{name}",
    method="PUT",
    context_extractor=_extract_replace,
    action="write",
)

delete_variable = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_variable_op),
    door=API_VARIABLES_DOOR.name,
    path="/api/variables/{name}",
    method="DELETE",
    action="write",
)

share_variable = register_operation_route(
    tai42_app,
    operation_metadata_of(_share_variable_op),
    door=API_VARIABLES_DOOR.name,
    path="/api/variables/{name}/share",
    method="POST",
    action="write",
)

unshare_variable = register_operation_route(
    tai42_app,
    operation_metadata_of(_unshare_variable_op),
    door=API_VARIABLES_DOOR.name,
    path="/api/variables/{name}/unshare",
    method="POST",
    action="write",
)
