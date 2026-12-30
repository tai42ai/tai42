"""Connections HTTP surface: ``/api/connections/*`` (all AUTHED).

- ``GET    /``                            — the caller's own connections and the shared ones (no tokens, no secrets).
- ``GET    /{id}``                        — one connection.
- ``POST   /start``                       — connect an account under one way.
- ``POST   /{id}/reconnect``              — re-run the recorded way, or re-make under another.
- ``DELETE /{id}``                        — disconnect.
- ``POST   /{id}/confirm-ask``            — say yes to the question a connect ask was left open on.
- ``PUT    /{id}/sub-services``           — change the enabled sub-services.
- ``PUT    /{id}/settings``               — set the connection's own settings.
- ``POST   /{id}/list-tools``             — list the connection's tools again.
- ``POST   /{id}/share`` / ``/unshare``   — the deployment's shared connection, or private again (fenced).
- ``POST   /tokens/reencrypt``            — re-encrypt every sealed blob under the current KEK (fenced).
- ``POST   /oauth/complete``              — finalize a sign-in callback (code + signed state).

Every door but the last is a thin adapter over the operations in
``tai42_skeleton.operations.connections`` — no connector logic lives here. Each mutating door's
body is parsed and validated at the HTTP edge into the operation's flat arguments (producing an
explicit 400 surface), and the request-derived ``origin`` is computed here and handed to the
operation so it stays request-free.

Success bodies are ``{"data": ...}``; failures are ``{"error": "<message>"}`` — except
``/oauth/complete``, whose ``{"data": {...}}`` body carries a ``kind`` discriminator AND a
load-bearing status code (every refusal is HTTP 400 with a ``kind`` body), so it stays a native
handler here. It decodes the HMAC-signed ``state`` envelope via ``oauth.state.decode``: the
single-use ``flow_id`` is recovered from that signed ``state``, and the token exchange reuses the
redirect URI stored in the flow state at authorize-start (so it stays byte-identical per RFC 6749).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, RootModel
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import (
    ConfirmAskRequest,
    ConnectAskOutcome,
    ConnectionSettingsRequest,
    PatchSubServicesRequest,
    ReconnectRequest,
    StartConnectRequest,
)
from tai42_contract.doors import DoorDeclaration
from tai42_kit.db import component_store_configured
from tai42_kit.doors import register_door

from tai42_skeleton.app.http import http_surface
from tai42_skeleton.app.route_registry import DeclaredRouteMetadata
from tai42_skeleton.connectors.oauth import state
from tai42_skeleton.connectors.oauth.authorization import OAuthAuthorizationCancelledError
from tai42_skeleton.connectors.oauth.redirect import compute_deployment_origin
from tai42_skeleton.connectors.service import connection_service
from tai42_skeleton.connectors.service.connection_service.complete import FLOW_GONE
from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.operations import (
    operation_metadata_of,
    register_operation_route,
)
from tai42_skeleton.operations.adapter import read_body, read_query_int
from tai42_skeleton.operations.connections import confirm_ask as _confirm_ask_op
from tai42_skeleton.operations.connections import disconnect as _disconnect_op
from tai42_skeleton.operations.connections import get_connection as _get_connection_op
from tai42_skeleton.operations.connections import list_connection_tools as _list_connection_tools_op
from tai42_skeleton.operations.connections import list_connections as _list_connections_op
from tai42_skeleton.operations.connections import patch_sub_services as _patch_sub_services_op
from tai42_skeleton.operations.connections import reconnect as _reconnect_op
from tai42_skeleton.operations.connections import reencrypt_connector_tokens as _reencrypt_connector_tokens_op
from tai42_skeleton.operations.connections import service_refusals
from tai42_skeleton.operations.connections import set_connection_settings as _set_connection_settings_op
from tai42_skeleton.operations.connections import share_connection as _share_connection_op
from tai42_skeleton.operations.connections import start_connect as _start_connect_op
from tai42_skeleton.operations.connections import unshare_connection as _unshare_connection_op
from tai42_skeleton.operations.errors import OperationError
from tai42_skeleton.operations.ownership_acts import ShareRequest

#: The connections family's door.
API_CONNECTIONS_DOOR = DoorDeclaration(
    name="api:connections",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page="connectors",
    owner=__name__,
)
register_door(API_CONNECTIONS_DOOR)


class OAuthComplete(BaseModel):
    """The redirect that ends a flow, as its page hands it over.

    The signed ``state`` and the ``code``, or a provider-reported ``error``, with the redirect's
    ``iss`` (the issuer that answered, RFC 9207) when it carried one. ``extras`` is what else an
    ``external`` way's page gave, handed to its connector.
    """

    state: str | None = None
    code: str | None = None
    error: str | None = None
    iss: str | None = None
    extras: dict[str, str] | None = None


class OAuthSuccess(ConnectAskOutcome):
    """A completed connection: its id and the same-origin ``return_url`` to send the person back to.

    Where the flow's start named a connect ask, ``ask`` is its id, and ``ask_held``, ``ask_confirm``
    or ``ask_closed`` says why it is not answered.
    """

    kind: Literal["success"]
    connection_id: str
    return_url: str


class OAuthCancelled(BaseModel):
    """The provider reported the user cancelled or denied the grant."""

    kind: Literal["cancelled"]
    message: str


class OAuthFailed(BaseModel):
    """A completion that was refused: ``reason`` is the refusal's text."""

    kind: Literal["failed"]
    reason: str


class OAuthNotConfigured(BaseModel):
    """No connector store configured: the flow cannot complete."""

    kind: Literal["not_configured"]


class OAuthCompletionResult(RootModel[Annotated[OAuthSuccess | OAuthCancelled, Field(discriminator="kind")]]):
    """What a flow that ended answers with a ``200``: the connection it made, or the person's cancel."""


class OAuthCompletionRefusal(RootModel[Annotated[OAuthFailed | OAuthNotConfigured, Field(discriminator="kind")]]):
    """What a flow that could not complete answers with a ``400``, in the same ``kind`` body."""


# -- HTTP-edge extractors (validate the body; compute request-derived args) ---


async def _extract_list_connections(request: Request) -> dict:
    """The optional ``?state=`` filter and ``?limit=`` page cap as the list operation's flat arguments.

    ``state`` stays a string the operation validates; ``limit`` is parsed to an int here (a
    non-integer is a loud 400), and the operation range-checks it.
    """
    return {"state": request.query_params.get("state"), "limit": read_query_int(request, "limit")}


async def _extract_start_connect(request: Request) -> dict:
    req = await read_body(request, StartConnectRequest)
    return {
        "connector_id": req.connector_id,
        "way": req.way,
        "fields": req.fields,
        "return_url": req.return_url,
        "ask": req.ask,
        "origin": compute_deployment_origin(request),
    }


async def _extract_reconnect(request: Request) -> dict:
    req = await read_body(request, ReconnectRequest)
    return {
        "way": req.way,
        "fields": req.fields,
        "return_url": req.return_url,
        "ask": req.ask,
        "origin": compute_deployment_origin(request),
    }


async def _extract_confirm_ask(request: Request) -> dict:
    return {"ask": (await read_body(request, ConfirmAskRequest)).ask}


async def _extract_patch_sub_services(request: Request) -> dict:
    req = await read_body(request, PatchSubServicesRequest)
    return {
        "enabled_sub_services": req.enabled_sub_services,
        "return_url": req.return_url,
        "origin": compute_deployment_origin(request),
    }


async def _extract_settings(request: Request) -> dict:
    return {"settings": (await read_body(request, ConnectionSettingsRequest)).settings}


async def _extract_share(request: Request) -> dict:
    req = await read_body(request, ShareRequest)
    return {"share_with": req.share_with}


# -- The connections and their acts (operation-backed) ------------------------

connections = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_connections_op),
    door=API_CONNECTIONS_DOOR.name,
    path="/api/connections",
    method="GET",
    context_extractor=_extract_list_connections,
    action="read",
)

start_connect = register_operation_route(
    tai42_app,
    operation_metadata_of(_start_connect_op),
    door=API_CONNECTIONS_DOOR.name,
    path="/api/connections/start",
    method="POST",
    context_extractor=_extract_start_connect,
    action="write",
)

reencrypt_connector_tokens = register_operation_route(
    tai42_app,
    operation_metadata_of(_reencrypt_connector_tokens_op),
    door=API_CONNECTIONS_DOOR.name,
    path="/api/connections/tokens/reencrypt",
    method="POST",
    action="fenced",
)

connection = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_connection_op),
    door=API_CONNECTIONS_DOOR.name,
    path="/api/connections/{connection_id}",
    method="GET",
    action="read",
)

disconnect = register_operation_route(
    tai42_app,
    operation_metadata_of(_disconnect_op),
    door=API_CONNECTIONS_DOOR.name,
    path="/api/connections/{connection_id}",
    method="DELETE",
    action="write",
)

reconnect = register_operation_route(
    tai42_app,
    operation_metadata_of(_reconnect_op),
    door=API_CONNECTIONS_DOOR.name,
    path="/api/connections/{connection_id}/reconnect",
    method="POST",
    context_extractor=_extract_reconnect,
    action="write",
)

confirm_ask = register_operation_route(
    tai42_app,
    operation_metadata_of(_confirm_ask_op),
    door=API_CONNECTIONS_DOOR.name,
    path="/api/connections/{connection_id}/confirm-ask",
    method="POST",
    context_extractor=_extract_confirm_ask,
    action="write",
)

patch_sub_services = register_operation_route(
    tai42_app,
    operation_metadata_of(_patch_sub_services_op),
    door=API_CONNECTIONS_DOOR.name,
    path="/api/connections/{connection_id}/sub-services",
    method="PUT",
    context_extractor=_extract_patch_sub_services,
    action="write",
)

set_connection_settings = register_operation_route(
    tai42_app,
    operation_metadata_of(_set_connection_settings_op),
    door=API_CONNECTIONS_DOOR.name,
    path="/api/connections/{connection_id}/settings",
    method="PUT",
    context_extractor=_extract_settings,
    action="write",
)

list_connection_tools = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_connection_tools_op),
    door=API_CONNECTIONS_DOOR.name,
    path="/api/connections/{connection_id}/list-tools",
    method="POST",
    action="write",
)

share_connection = register_operation_route(
    tai42_app,
    operation_metadata_of(_share_connection_op),
    door=API_CONNECTIONS_DOOR.name,
    path="/api/connections/{connection_id}/share",
    method="POST",
    context_extractor=_extract_share,
    action="fenced",
)

unshare_connection = register_operation_route(
    tai42_app,
    operation_metadata_of(_unshare_connection_op),
    door=API_CONNECTIONS_DOOR.name,
    path="/api/connections/{connection_id}/unshare",
    method="POST",
    action="fenced",
)


# -- OAuth completion (native: discriminated body + load-bearing status) ------


def _completed(status_code: int, **data: Any) -> JSONResponse:
    return JSONResponse({"data": data}, status_code=status_code)


def _cancelled() -> JSONResponse:
    return _completed(200, kind="cancelled", message="Sign-in cancelled.")


def _failed(reason: str) -> JSONResponse:
    return _completed(400, kind="failed", reason=reason)


def _flow_of(state_param: str | None) -> str | None:
    """The single-use flow id the HMAC-signed ``state`` carries; ``None`` where there is none, or it is forged."""
    if not state_param:
        return None
    try:
        return state.decode(state_param).flow_id
    except state.StateInvalidError:
        return None


@http_surface().custom_route(
    "/api/connections/oauth/complete",
    door=API_CONNECTIONS_DOOR.name,
    methods=["POST"],
    summary="Complete an OAuth connection flow",
    tags=["connections"],
    request_model=OAuthComplete,
    response_model=OAuthCompletionResult,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=True,
        error_statuses=(401, 500),
        success_status=200,
        error_models={400: OAuthCompletionRefusal},
    ),
    action="write",
)
async def oauth_complete(request: Request) -> Response:
    """Complete an OAuth connection flow, serving the discriminated ``/oauth/complete`` body.

    A provider ``error`` with no flow to check its issuer against is the person's cancel.
    """
    # The OFF state rides this door's own ``kind`` body, never the ``{"error": ...}`` shape or a 501.
    if not component_store_configured(SKELETON_COMPONENT):
        return _completed(400, kind="not_configured")
    try:
        redirect = await read_body(request, OAuthComplete)
        with service_refusals():
            flow_id = _flow_of(redirect.state)
            if flow_id is None:
                return _cancelled() if redirect.error else _failed(FLOW_GONE)
            # The completion checks the redirect's issuer against the login before it
            # acts on a provider error or the code.
            try:
                result = await connection_service.complete_connect(
                    flow_id=flow_id,
                    code=redirect.code,
                    iss=redirect.iss,
                    error=redirect.error or None,
                    extras=redirect.extras,
                )
            except OAuthAuthorizationCancelledError:
                return _cancelled()
    except OperationError as exc:
        return _failed(exc.message)
    return _completed(
        200,
        kind="success",
        connection_id=result.connection_id,
        return_url=result.return_url,
        **result.ask_outcome.model_dump(exclude_none=True),
    )
