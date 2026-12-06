"""Connections HTTP surface: ``/api/connections/*`` (all AUTHED).

- ``GET    /connectors``                  — the installed services with a connector, their ways and cardinality.
- ``GET    /``                            — the caller's own connections and the shared ones (no secrets).
- ``GET    /{id}``                        — one connection.
- ``POST   /start``                       — connect an account under one way.
- ``POST   /{id}/reconnect``              — re-run the recorded way, or re-make under another.
- ``DELETE /{id}``                        — disconnect.
- ``PUT    /{id}/sub-services``           — change the enabled sub-services.
- ``POST   /{id}/share`` / ``/unshare``   — the deployment's shared connection, or private again (fenced).
- ``POST   /tokens/reencrypt``            — re-encrypt all token and client blobs under the current KEK (fenced).
- ``POST   /oauth/complete``              — finalize a sign-in callback (code + signed state).

Every door but the last is a thin adapter over the operations in
``tai42_skeleton.operations.connections`` — no connector logic lives here. Each mutating door's
body is parsed and validated at the HTTP edge into the operation's flat arguments (producing an
explicit 400 surface), and the request-derived ``origin`` is computed here and handed to the
operation so it stays request-free.

Success bodies are ``{"data": ...}``; failures are ``{"error": "<message>"}`` — except
``/oauth/complete``, whose ``{"data": {...}}`` body carries a ``kind`` discriminator AND a
load-bearing status code (a failed exchange is HTTP 400 with a ``kind`` body), so it stays a native
handler here. It decodes the HMAC-signed ``state`` envelope via ``oauth.state.decode``: the
single-use ``flow_id`` is recovered from that signed ``state``, and the token exchange reuses the
redirect URI stored in the flow state at authorize-start (so it stays byte-identical per RFC 6749).
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, RootModel, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.connectors.errors import ConnectorClientRequiredError
from tai42_contract.connectors.models import (
    ConnectAskOutcome,
    PatchSubServicesRequest,
    ReconnectRequest,
    StartConnectRequest,
)
from tai42_contract.connectors.service import ConnectionConflictError
from tai42_contract.doors import DoorDeclaration
from tai42_contract.ownership import OwnerEndedError, RecordOutOfReachError
from tai42_kit.db import component_store_configured
from tai42_kit.doors import register_door

from tai42_skeleton.app.http import http_surface
from tai42_skeleton.app.route_registry import DeclaredRouteMetadata
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth import state
from tai42_skeleton.connectors.oauth.authorization import OAuthAuthorizationCancelledError, OAuthIssuerMismatchError
from tai42_skeleton.connectors.oauth.redirect import compute_deployment_origin
from tai42_skeleton.connectors.service import connection_service
from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.operations import (
    BadRequestError,
    PermissionDeniedError,
    operation_metadata_of,
    register_operation_route,
)
from tai42_skeleton.operations.adapter import read_json_object, validation_error_fields
from tai42_skeleton.operations.connections import disconnect as _disconnect_op
from tai42_skeleton.operations.connections import get_connection as _get_connection_op
from tai42_skeleton.operations.connections import list_connections as _list_connections_op
from tai42_skeleton.operations.connections import list_connectors_directory as _list_connectors_op
from tai42_skeleton.operations.connections import patch_sub_services as _patch_sub_services_op
from tai42_skeleton.operations.connections import reconnect as _reconnect_op
from tai42_skeleton.operations.connections import reencrypt_connector_tokens as _reencrypt_connector_tokens_op
from tai42_skeleton.operations.connections import share_connection as _share_connection_op
from tai42_skeleton.operations.connections import start_connect as _start_connect_op
from tai42_skeleton.operations.connections import unshare_connection as _unshare_connection_op
from tai42_skeleton.operations.ownership_acts import ShareRequest

#: The connections family's door.
API_CONNECTIONS_DOOR = DoorDeclaration(
    name="api:connections",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page="connections",
    owner=__name__,
)
register_door(API_CONNECTIONS_DOOR)


class OAuthComplete(BaseModel):
    """The OAuth provider callback payload.

    The signed ``state`` and the authorization ``code``, or a provider-reported ``error``, with the
    redirect's ``iss`` (the issuer that answered, RFC 9207) when it carried one.
    """

    state: str | None = None
    code: str | None = None
    error: str | None = None
    iss: str | None = None


class OAuthNotConfigured(BaseModel):
    """No connector store configured — the flow cannot complete (served 400)."""

    kind: Literal["not_configured"]


class OAuthCancelled(BaseModel):
    """The provider reported the user cancelled or denied the grant (served 200)."""

    kind: Literal["cancelled"]
    message: str


class OAuthFailed(BaseModel):
    """A post-exchange completion failure, served 400.

    ``reason`` is the failure class name (invalid state, a held slot, CAS miss, a connector no
    longer installed).
    """

    kind: Literal["failed"]
    reason: str


class OAuthSuccess(ConnectAskOutcome):
    """A completed connection (served 200): its id and the same-origin ``return_url`` to send the person back to.

    Where the sign-in's start named a connect ask, ``ask_held`` or ``ask_closed`` says what became of it.
    """

    kind: Literal["success"]
    connection_id: str
    return_url: str


class OAuthCompletionResult(
    RootModel[
        Annotated[
            OAuthNotConfigured | OAuthCancelled | OAuthFailed | OAuthSuccess,
            Field(discriminator="kind"),
        ]
    ]
):
    """The discriminated ``/oauth/complete`` body.

    The door serves ALL four variants through the ``{"data": {"kind": ...}}`` envelope (never the
    ``{"error": ...}`` shape): ``cancelled``/``success`` answer 200, ``not_configured``/``failed``
    answer 400 with the same discriminated body, so the union describes the route's whole success
    surface honestly. The HTTP status is a router behavior, not part of this body model.
    """


def _error(message: str, status_code: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


# -- HTTP-edge extractors (validate the body; compute request-derived args) ---


def _parse_body[M: BaseModel](request_body: dict, model: type[M]) -> M:
    try:
        return model.model_validate(request_body)
    except ValidationError as exc:
        # Field paths + error types only — never the rejected input values (a body may carry a secret).
        raise BadRequestError("invalid request body", extra={"fields": validation_error_fields(exc)}) from exc


async def _body_of[M: BaseModel](request: Request, model: type[M]) -> M:
    return _parse_body(await read_json_object(request), model)


async def _extract_list_connections(request: Request) -> dict:
    """The optional ``?state=`` filter and ``?limit=`` page cap as the list operation's flat arguments.

    ``state`` stays a string the operation validates; ``limit`` is parsed to an int here (a
    non-integer is a loud 400), and the operation range-checks it.
    """
    raw_limit = request.query_params.get("limit")
    if raw_limit is None:
        limit: int | None = None
    else:
        try:
            limit = int(raw_limit)
        except ValueError as exc:
            raise BadRequestError(f"limit must be an integer: {raw_limit!r}") from exc
    return {"state": request.query_params.get("state"), "limit": limit}


async def _extract_start_connect(request: Request) -> dict:
    req = await _body_of(request, StartConnectRequest)
    return {
        "connector_id": req.connector_id,
        "way": req.way,
        "fields": req.fields,
        "return_url": req.return_url,
        "ask": req.ask,
        "origin": compute_deployment_origin(request),
    }


async def _extract_reconnect(request: Request) -> dict:
    req = await _body_of(request, ReconnectRequest)
    return {
        "way": req.way,
        "fields": req.fields,
        "return_url": req.return_url,
        "ask": req.ask,
        "origin": compute_deployment_origin(request),
    }


async def _extract_patch_sub_services(request: Request) -> dict:
    req = await _body_of(request, PatchSubServicesRequest)
    return {
        "enabled_sub_services": req.enabled_sub_services,
        "return_url": req.return_url,
        "origin": compute_deployment_origin(request),
    }


async def _extract_share(request: Request) -> dict:
    req = await _body_of(request, ShareRequest)
    return {"share_with": req.share_with}


# -- The directory, the connections and their acts (operation-backed) ---------

# The directory is registered before ``/{connection_id}`` so its literal segment is never read as an id.
connectors = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_connectors_op),
    door=API_CONNECTIONS_DOOR.name,
    path="/api/connections/connectors",
    method="GET",
    action="read",
)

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

patch_sub_services = register_operation_route(
    tai42_app,
    operation_metadata_of(_patch_sub_services_op),
    door=API_CONNECTIONS_DOOR.name,
    path="/api/connections/{connection_id}/sub-services",
    method="PUT",
    context_extractor=_extract_patch_sub_services,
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


def _cancelled() -> JSONResponse:
    return JSONResponse({"data": {"kind": "cancelled", "message": "Sign-in cancelled."}})


def _parse_completion(body: dict) -> tuple[str, str | None, str | None, str | None] | Response:
    """Read ``(flow_id, code, iss, error)`` from the completion body, or the answer that ends the request.

    A provider ``error`` whose ``state`` is missing or does not decode answers "cancelled": there is
    no login to check its issuer against. Without an ``error``, a missing ``state`` or ``code`` is a
    400 and a tampered ``state`` a discriminated ``StateInvalid`` failure.
    """
    provider_error = body.get("error")
    state_param = body.get("state")
    code = body.get("code")
    iss = body.get("iss")
    if iss is not None and not isinstance(iss, str):
        return _error("iss must be a string", 400)
    if not isinstance(state_param, str) or not state_param:
        return _cancelled() if provider_error else _error("state is required", 400)
    if not provider_error and (not isinstance(code, str) or not code):
        return _error("code is required", 400)
    # Recover the single-use flow_id from the HMAC-signed state. A tampered
    # or forged envelope is a loud 400 with a discriminated body.
    try:
        decoded = state.decode(state_param)
    except state.StateInvalidError:
        if provider_error:
            return _cancelled()
        return JSONResponse({"data": {"kind": "failed", "reason": "StateInvalid"}}, status_code=400)
    return (
        decoded.flow_id,
        code if isinstance(code, str) else None,
        iss,
        str(provider_error) if provider_error else None,
    )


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
        error_statuses=(400, 401, 500),
        success_status=200,
    ),
    action="write",
)
async def oauth_complete(request: Request) -> Response:
    """Complete an OAuth connection flow, serving the discriminated ``/oauth/complete`` body."""
    # OFF gate: with no connector store configured the flow cannot complete. This
    # door carries a discriminated ``{"data": {"kind": ...}}`` body with a
    # load-bearing status, so the OFF state rides that native envelope — a 400 with
    # ``kind: "not_configured"`` — never the ``{"error": ...}`` shape and never a 501.
    if not component_store_configured(SKELETON_COMPONENT):
        return JSONResponse({"data": {"kind": "not_configured"}}, status_code=400)
    try:
        body = await read_json_object(request)
    except BadRequestError as exc:
        return _error(exc.message, 400)

    parsed = _parse_completion(body)
    if isinstance(parsed, Response):
        return parsed
    flow_id, code, iss, provider_error = parsed
    try:
        # The completion checks the redirect's issuer against the login before it
        # acts on a provider error or the code.
        result = await connection_service.complete_connect(flow_id=flow_id, code=code, iss=iss, error=provider_error)
    except OAuthAuthorizationCancelledError:
        return _cancelled()
    except OAuthIssuerMismatchError:
        # The provider's error fields are neither acted on nor shown.
        return JSONResponse({"data": {"kind": "failed", "reason": "IssuerMismatch"}}, status_code=400)
    except (
        ConnectionConflictError,
        connection_service.ConnectionNotFoundError,
        connection_service.ConcurrentConnectionUpdateError,
        ConnectorClientRequiredError,
        oauth_client.OAuthError,
        OwnerEndedError,
        RecordOutOfReachError,
        PermissionDeniedError,
    ) as exc:
        # A completion failure (a held slot, CAS miss, the connection vanished, the login's
        # client removed or refused since the start, a connector no longer installed
        # surfaced as OAuthError, the owner ended, or the record passed, since the start, or
        # the flow's principal no longer bound for its ask) is a 4xx discriminated failure,
        # never a raw 500.
        return JSONResponse({"data": {"kind": "failed", "reason": type(exc).__name__}}, status_code=400)

    return JSONResponse(
        {
            "data": {
                "kind": "success",
                "connection_id": result.connection_id,
                "return_url": result.return_url,
                **result.ask_outcome.model_dump(exclude_none=True),
            }
        }
    )
