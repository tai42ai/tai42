"""The well-known metadata documents an MCP client reads before it signs in (PUBLIC).

``GET /.well-known/oauth-protected-resource/{endpoint_path}``: one RFC 9728 document per MCP
endpoint, naming the endpoint's public URL (``resource``), the authorization servers it accepts
tokens from, and how a token is presented. Served only while the deployment advertises an
authorization server and only for the path of an MCP endpoint itself; every other request is a
404. The answer is the same for every well-formed sub-MCP slug, registered or not, so the
document reveals no slug.

``GET /.well-known/oauth-authorization-server``: the RFC 8414 metadata of the authorization
server the deployment itself runs, given by the identity provider that runs it, with the
deployment's public address as ``issuer``; a 404 where it runs none.

Both are public by their own ``authed=False`` declaration and acknowledged by their template in
``ACCESS_CONTROL_ACKNOWLEDGED_PUBLIC_ROUTES``; they read no credential. Mounted in the
always-on core router tier, so a pointer never names a document a lean deployment does not
serve.
"""

from __future__ import annotations

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse
from tai42_contract.access_control.identity import AuthorizationServerMetadata
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.access_control.advertised import (
    PROTECTED_RESOURCE_METADATA_PREFIX,
    advertised_authorization_servers,
    mcp_resource_url,
    own_authorization_server,
)
from tai42_skeleton.access_control.path_canon import MalformedPathError, canonicalize_path
from tai42_skeleton.app.mcp_endpoints import mcp_endpoint_for

#: The well-known family's door.
WELL_KNOWN_DOOR = DoorDeclaration(
    name="well-known",
    identity="public",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(WELL_KNOWN_DOOR)


class ProtectedResourceMetadata(BaseModel):
    """The RFC 9728 protected-resource metadata of one MCP endpoint."""

    resource: str
    authorization_servers: list[str]
    bearer_methods_supported: list[str]


class AuthorizationServerDocument(AuthorizationServerMetadata):
    """The RFC 8414 metadata of the authorization server the deployment itself runs."""

    issuer: str


def _not_found() -> JSONResponse:
    return JSONResponse({"error": "not found"}, status_code=404)


@tai42_app.http.custom_route(
    f"{PROTECTED_RESOURCE_METADATA_PREFIX}/{{endpoint_path:path}}",
    door=WELL_KNOWN_DOOR.name,
    methods=["GET"],
    summary="MCP endpoint protected-resource metadata",
    tags=["mcp"],
    response_model=ProtectedResourceMetadata,
    enveloped=False,
    authed=False,
)
async def protected_resource_metadata(request: Request) -> JSONResponse:
    """Answer the protected-resource metadata of the MCP endpoint at ``endpoint_path``, or 404."""
    servers = advertised_authorization_servers()
    if not servers:
        return _not_found()
    try:
        endpoint = canonicalize_path(f"/{request.path_params['endpoint_path']}")
    except MalformedPathError:
        return _not_found()
    if mcp_endpoint_for(endpoint) != endpoint:
        return _not_found()
    body = ProtectedResourceMetadata(
        resource=mcp_resource_url(endpoint),
        authorization_servers=list(servers),
        bearer_methods_supported=["header"],
    )
    return JSONResponse(body.model_dump(), headers={"Cache-Control": "no-store"})


@tai42_app.http.custom_route(
    "/.well-known/oauth-authorization-server",
    door=WELL_KNOWN_DOOR.name,
    methods=["GET"],
    summary="The deployment's authorization-server metadata",
    tags=["mcp"],
    response_model=AuthorizationServerDocument,
    enveloped=False,
    authed=False,
)
async def authorization_server_metadata(request: Request) -> JSONResponse:  # noqa: ARG001 - the server hands every route handler its request
    """Answer the metadata of the authorization server the deployment itself runs, or 404."""
    own_server = own_authorization_server()
    if own_server is None:
        return _not_found()
    issuer, metadata = own_server
    body = AuthorizationServerDocument(issuer=issuer, **metadata.model_dump())
    return JSONResponse(body.model_dump(), headers={"Cache-Control": "no-store"})
