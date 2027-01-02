"""The sandbox profiles' HTTP surface (AUTHED), thin adapters over ``tai42_skeleton.operations.sandbox_profiles``.

- ``GET  /api/sandbox/profiles``                — the profiles in the caller's reach.
- ``POST /api/sandbox/profiles``                — create one (fenced).
- ``GET  /api/sandbox/profiles/{name}``         — one in the caller's reach.
- ``PUT  /api/sandbox/profiles/{name}``         — edit the values of one, whoever owns it (fenced).
- ``DELETE /api/sandbox/profiles/{name}``       — delete one, its owner's act.
- ``POST /api/sandbox/profiles/{name}/share``   — share one, its owner's act.
- ``POST /api/sandbox/profiles/{name}/unshare`` — return one to private, its owner's act.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.sandbox_profiles import SANDBOX_PROFILE_KIND
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import read_json_object, register_operation_route, validate_body
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.response_models.sandbox import SandboxProfileCreate, SandboxProfileEdit
from tai42_skeleton.operations.sandbox import API_SANDBOX_DOOR
from tai42_skeleton.operations.sandbox_profiles import create_sandbox_profile as _create_sandbox_profile_op
from tai42_skeleton.operations.sandbox_profiles import delete_sandbox_profile as _delete_sandbox_profile_op
from tai42_skeleton.operations.sandbox_profiles import edit_sandbox_profile as _edit_sandbox_profile_op
from tai42_skeleton.operations.sandbox_profiles import get_sandbox_profile as _get_sandbox_profile_op
from tai42_skeleton.operations.sandbox_profiles import list_sandbox_profiles as _list_sandbox_profiles_op
from tai42_skeleton.operations.sandbox_profiles import share_sandbox_profile as _share_sandbox_profile_op
from tai42_skeleton.operations.sandbox_profiles import unshare_sandbox_profile as _unshare_sandbox_profile_op

register_door(API_SANDBOX_DOOR)

_PROFILES_PATH = "/api/sandbox/profiles"
_PROFILE_PATH = f"{_PROFILES_PATH}/{{name}}"


async def _extract_create(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    return validate_body(SandboxProfileCreate, body, SANDBOX_PROFILE_KIND.noun.one).model_dump()


async def _extract_edit(request: Request) -> dict[str, Any]:
    # A field the body left out stays out: its ``null`` is a value of its own.
    body = await read_json_object(request)
    return validate_body(SandboxProfileEdit, body, SANDBOX_PROFILE_KIND.noun.one).model_dump(exclude_unset=True)


list_sandbox_profiles = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_sandbox_profiles_op),
    door=API_SANDBOX_DOOR.name,
    path=_PROFILES_PATH,
    method="GET",
    action="read",
)

create_sandbox_profile = register_operation_route(
    tai42_app,
    operation_metadata_of(_create_sandbox_profile_op),
    door=API_SANDBOX_DOOR.name,
    path=_PROFILES_PATH,
    method="POST",
    context_extractor=_extract_create,
    success_status=201,
    action="fenced",
)

get_sandbox_profile = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_sandbox_profile_op),
    door=API_SANDBOX_DOOR.name,
    path=_PROFILE_PATH,
    method="GET",
    action="read",
)

edit_sandbox_profile = register_operation_route(
    tai42_app,
    operation_metadata_of(_edit_sandbox_profile_op),
    door=API_SANDBOX_DOOR.name,
    path=_PROFILE_PATH,
    method="PUT",
    context_extractor=_extract_edit,
    action="fenced",
)

delete_sandbox_profile = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_sandbox_profile_op),
    door=API_SANDBOX_DOOR.name,
    path=_PROFILE_PATH,
    method="DELETE",
    action="write",
)

share_sandbox_profile = register_operation_route(
    tai42_app,
    operation_metadata_of(_share_sandbox_profile_op),
    door=API_SANDBOX_DOOR.name,
    path=f"{_PROFILE_PATH}/share",
    method="POST",
    action="write",
)

unshare_sandbox_profile = register_operation_route(
    tai42_app,
    operation_metadata_of(_unshare_sandbox_profile_op),
    door=API_SANDBOX_DOOR.name,
    path=f"{_PROFILE_PATH}/unshare",
    method="POST",
    action="write",
)
