"""The admin-only principal-management doors under ``/api/auth/principals``.

``GET`` (list) is an admin-only ``secret`` read; ``POST`` (create), ``PUT`` (update) and
``DELETE`` are admin-only ``fenced`` mutations, and ``GET .../end``, what a delete would do, is
as ``fenced`` as the delete — the same action-class fence the role doors carry. The action-class is
the gate fence; the op-level ``require_admin`` is defense in depth behind it. The routes sit under
the reserved ``/api/auth`` namespace, so the control-plane gate admin-gates them with no
per-deployment route row.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door
from tai42_kit.model_refusals import validation_error_fields

from tai42_skeleton.operations.adapter import read_optional_json_object, register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import ValidationRejectedError
from tai42_skeleton.operations.principals import PrincipalDelete
from tai42_skeleton.operations.principals import create_principal as _create_principal_op
from tai42_skeleton.operations.principals import delete_principal as _delete_principal_op
from tai42_skeleton.operations.principals import list_principals as _list_principals_op
from tai42_skeleton.operations.principals import read_principal_end as _read_principal_end_op
from tai42_skeleton.operations.principals import update_principal as _update_principal_op

#: The principals family's door.
API_PRINCIPALS_DOOR = DoorDeclaration(
    name="api:principals",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(API_PRINCIPALS_DOOR)


async def _extract_delete(request: Request) -> dict[str, Any]:
    """The delete's optional ``owned``; a request with no body names no choice."""
    body = await read_optional_json_object(request)
    if body is None:
        return {"owned": None}
    try:
        return dict(PrincipalDelete.model_validate(body))
    except ValidationError as exc:
        fields = validation_error_fields(exc)
        raise ValidationRejectedError("invalid request body", extra={"fields": fields}) from exc


list_principals = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_principals_op),
    door=API_PRINCIPALS_DOOR.name,
    path="/api/auth/principals",
    method="GET",
    action="secret",
)

create_principal = register_operation_route(
    tai42_app,
    operation_metadata_of(_create_principal_op),
    door=API_PRINCIPALS_DOOR.name,
    path="/api/auth/principals",
    method="POST",
    action="fenced",
)

update_principal = register_operation_route(
    tai42_app,
    operation_metadata_of(_update_principal_op),
    door=API_PRINCIPALS_DOOR.name,
    path="/api/auth/principals/{user_id}",
    method="PUT",
    action="fenced",
)

delete_principal = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_principal_op),
    door=API_PRINCIPALS_DOOR.name,
    path="/api/auth/principals/{user_id}",
    method="DELETE",
    context_extractor=_extract_delete,
    action="fenced",
)

read_principal_end = register_operation_route(
    tai42_app,
    operation_metadata_of(_read_principal_end_op),
    door=API_PRINCIPALS_DOOR.name,
    path="/api/auth/principals/{user_id}/end",
    method="GET",
    action="fenced",
)

# A person's id may hold a slash: these doors match on the raw path, so an encoded ``%2F``
# stays inside its one segment.
tai42_app.http.use_raw_path_key("/api/auth/principals/{user_id}")
