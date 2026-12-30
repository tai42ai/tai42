"""Connectors HTTP surface: ``/api/connectors/*`` (all AUTHED).

- ``GET    /``                      — the connectors the caller reaches or may connect, the categories, the types.
- ``POST   /``                      — create a custom connector.
- ``POST   /discover``              — ask a server for its name and its sign-in.
- ``GET    /{id}``                  — one connector and its tools.
- ``PUT    /{id}``                  — the owner's edit of a custom connector.
- ``DELETE /{id}``                  — the owner's delete.
- ``POST   /{id}/share`` / ``/unshare`` — the owner's share.
- ``PUT|GET|DELETE /{id}/vendor-app`` — an installed connector's vendor app (fenced).
- ``GET    /{id}/vendor-app/discovery`` — the sign-in services it can belong to (fenced).

``{id}`` is a connector's id or its name. Every door is a thin adapter over the operations in
``tai42_skeleton.operations.connectors`` and ``tai42_skeleton.operations.connector_vendor_app``: a body is
validated here into the operation's flat arguments, a secret it carries never repeated in a refusal.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import VendorAppRequest
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.connectors.custom.create import ConnectorCreate
from tai42_skeleton.connectors.custom.edit import ConnectorEdit
from tai42_skeleton.operations import operation_metadata_of, register_operation_route
from tai42_skeleton.operations.adapter import read_body, read_json_object, validate_body
from tai42_skeleton.operations.connector_vendor_app import delete_vendor_app as _delete_vendor_app_op
from tai42_skeleton.operations.connector_vendor_app import discover_vendor_app as _discover_vendor_app_op
from tai42_skeleton.operations.connector_vendor_app import get_vendor_app as _get_vendor_app_op
from tai42_skeleton.operations.connector_vendor_app import put_vendor_app as _put_vendor_app_op
from tai42_skeleton.operations.connectors import create_connector as _create_connector_op
from tai42_skeleton.operations.connectors import delete_connector as _delete_connector_op
from tai42_skeleton.operations.connectors import discover_connector as _discover_connector_op
from tai42_skeleton.operations.connectors import edit_connector as _edit_connector_op
from tai42_skeleton.operations.connectors import get_connector as _get_connector_op
from tai42_skeleton.operations.connectors import list_connectors as _list_connectors_op
from tai42_skeleton.operations.connectors import share_connector as _share_connector_op
from tai42_skeleton.operations.connectors import unshare_connector as _unshare_connector_op
from tai42_skeleton.operations.ownership_acts import ShareRequest

#: The connectors family's door.
API_CONNECTORS_DOOR = DoorDeclaration(
    name="api:connectors",
    identity="caller",
    thread="one-shot",
    may_start=("tool-run",),
    studio_page="connectors",
    owner=__name__,
)
register_door(API_CONNECTORS_DOOR)

_CONNECTORS_PATH = "/api/connectors"
_CONNECTOR_PATH = f"{_CONNECTORS_PATH}/{{connector_id}}"
_VENDOR_APP_PATH = f"{_CONNECTOR_PATH}/vendor-app"


# -- HTTP-edge extractors ---------------------------------------------------------------------------


def _given(body: BaseModel) -> dict[str, Any]:
    """The fields ``body`` was sent, as the operation's arguments."""
    return {field: getattr(body, field) for field in body.model_fields_set}


async def _extract_create(request: Request) -> dict[str, Any]:
    return _given(validate_body(ConnectorCreate, await read_json_object(request), "connector"))


async def _extract_edit(request: Request) -> dict[str, Any]:
    return _given(validate_body(ConnectorEdit, await read_json_object(request), "connector"))


async def _extract_share(request: Request) -> dict[str, Any]:
    return _given(await read_body(request, ShareRequest))


async def _extract_put_vendor_app(request: Request) -> dict[str, Any]:
    body = await read_body(request, VendorAppRequest)
    return {
        "client_id": body.client_id,
        "client_secret": body.client_secret.get_secret_value() if body.client_secret is not None else None,
        "token_endpoint_auth_method": body.token_endpoint_auth_method,
        "issuer": body.issuer,
    }


# -- The connectors ---------------------------------------------------------------------------------

list_connectors = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_connectors_op),
    door=API_CONNECTORS_DOOR.name,
    path=_CONNECTORS_PATH,
    method="GET",
    action="read",
)

create_connector = register_operation_route(
    tai42_app,
    operation_metadata_of(_create_connector_op),
    door=API_CONNECTORS_DOOR.name,
    path=_CONNECTORS_PATH,
    method="POST",
    context_extractor=_extract_create,
    success_status=201,
    action="write",
)

discover_connector = register_operation_route(
    tai42_app,
    operation_metadata_of(_discover_connector_op),
    door=API_CONNECTORS_DOOR.name,
    path=f"{_CONNECTORS_PATH}/discover",
    method="POST",
    action="write",
)

get_connector = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_connector_op),
    door=API_CONNECTORS_DOOR.name,
    path=_CONNECTOR_PATH,
    method="GET",
    action="read",
)

edit_connector = register_operation_route(
    tai42_app,
    operation_metadata_of(_edit_connector_op),
    door=API_CONNECTORS_DOOR.name,
    path=_CONNECTOR_PATH,
    method="PUT",
    context_extractor=_extract_edit,
    action="write",
)

delete_connector = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_connector_op),
    door=API_CONNECTORS_DOOR.name,
    path=_CONNECTOR_PATH,
    method="DELETE",
    action="write",
)

share_connector = register_operation_route(
    tai42_app,
    operation_metadata_of(_share_connector_op),
    door=API_CONNECTORS_DOOR.name,
    path=f"{_CONNECTOR_PATH}/share",
    method="POST",
    context_extractor=_extract_share,
    action="write",
)

unshare_connector = register_operation_route(
    tai42_app,
    operation_metadata_of(_unshare_connector_op),
    door=API_CONNECTORS_DOOR.name,
    path=f"{_CONNECTOR_PATH}/unshare",
    method="POST",
    action="write",
)


# -- The vendor app of an installed connector -------------------------------------------------------

put_vendor_app = register_operation_route(
    tai42_app,
    operation_metadata_of(_put_vendor_app_op),
    door=API_CONNECTORS_DOOR.name,
    path=_VENDOR_APP_PATH,
    method="PUT",
    context_extractor=_extract_put_vendor_app,
    action="fenced",
)

get_vendor_app = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_vendor_app_op),
    door=API_CONNECTORS_DOOR.name,
    path=_VENDOR_APP_PATH,
    method="GET",
    action="fenced",
)

delete_vendor_app = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_vendor_app_op),
    door=API_CONNECTORS_DOOR.name,
    path=_VENDOR_APP_PATH,
    method="DELETE",
    action="fenced",
)

discover_vendor_app = register_operation_route(
    tai42_app,
    operation_metadata_of(_discover_vendor_app_op),
    door=API_CONNECTORS_DOOR.name,
    path=f"{_VENDOR_APP_PATH}/discovery",
    method="GET",
    action="fenced",
)
