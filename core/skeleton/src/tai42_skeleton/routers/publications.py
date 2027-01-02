"""The publications' HTTP surface, thin adapters over ``tai42_skeleton.operations.publications``.

The publish takes a JSON body, which names a session's work or a stored file, or a multipart form of uploaded files, so
it stays a handler over the same acts. ``GET /api/publishing/tls-ask`` is public and answers a front door that issues
certificates on demand.
"""

from __future__ import annotations

import math
from typing import Any, Final

from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_contract.errors import OperationError
from tai42_kit.doors import register_door

from tai42_skeleton.app.http import http_surface
from tai42_skeleton.app.route_registry.metadata import DeclaredRouteMetadata
from tai42_skeleton.operations import publications as operations
from tai42_skeleton.operations.adapter import (
    attach_operation_route,
    read_json_object,
    register_operation_route,
    validate_body,
)
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.limits.defaults import person_settings_defaults
from tai42_skeleton.operations.publications.create import PublicationCreate
from tai42_skeleton.operations.publications.publish import PublishOptions, VersionPublish, publish_upload
from tai42_skeleton.operations.publications.settings_write import sent_settings
from tai42_skeleton.operations.publications.views import PublishedVersionView
from tai42_skeleton.publications.publishing_read import require_publishing
from tai42_skeleton.publications.sources import UploadedFile
from tai42_skeleton.publications.tls_ask import is_served_custom_domain

#: The publications family's door.
API_PUBLICATIONS_DOOR = DoorDeclaration(
    name="api:publications",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page="publishing",
    owner=__name__,
)
#: The door of the deployment's publishing facts.
API_PUBLISHING_DOOR = DoorDeclaration(
    name="api:publishing",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
#: The door a front door asks at before it gets a custom domain's certificate.
TLS_ASK_DOOR = DoorDeclaration(
    name="tls-ask",
    identity="public",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
for _door in (API_PUBLICATIONS_DOOR, API_PUBLISHING_DOOR, TLS_ASK_DOOR):
    register_door(_door)

_PUBLICATIONS_PATH: Final = "/api/publications"
_PUBLICATION_PATH: Final = f"{_PUBLICATIONS_PATH}/{{name}}"
_VERSIONS_PATH: Final = f"{_PUBLICATION_PATH}/versions"

_MULTIPART: Final = "multipart/form-data"

#: The publish's body bound: the files of the largest version, and as much again for the framing of their parts. Read
#: at the router's import, which every epoch build repeats after its settings reset.
_MAX_VERSION_BYTES = person_settings_defaults().publications_max_version_bytes
_PUBLISH_MAX_BODY_BYTES = 2 * _MAX_VERSION_BYTES


async def _extract_create(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    return validate_body(PublicationCreate, body, "publication").model_dump(exclude_unset=True)


async def _extract_settings(request: Request) -> dict[str, Any]:
    # A field the body left out stays out: its ``null`` is a value of its own.
    sent = sent_settings(await read_json_object(request)).model_dump(exclude_unset=True)
    return {"name": request.path_params["name"], **sent}


list_publications = register_operation_route(
    tai42_app,
    operation_metadata_of(operations.list_publications),
    door=API_PUBLICATIONS_DOOR.name,
    path=_PUBLICATIONS_PATH,
    method="GET",
    action="read",
)

create_publication = register_operation_route(
    tai42_app,
    operation_metadata_of(operations.create_publication),
    door=API_PUBLICATIONS_DOOR.name,
    path=_PUBLICATIONS_PATH,
    method="POST",
    context_extractor=_extract_create,
    success_status=201,
    action="write",
)

get_publication = register_operation_route(
    tai42_app,
    operation_metadata_of(operations.get_publication),
    door=API_PUBLICATIONS_DOOR.name,
    path=_PUBLICATION_PATH,
    method="GET",
    action="read",
)

delete_publication = register_operation_route(
    tai42_app,
    operation_metadata_of(operations.delete_publication),
    door=API_PUBLICATIONS_DOOR.name,
    path=_PUBLICATION_PATH,
    method="DELETE",
    action="write",
)

list_publication_versions = register_operation_route(
    tai42_app,
    operation_metadata_of(operations.list_publication_versions),
    door=API_PUBLICATIONS_DOOR.name,
    path=_VERSIONS_PATH,
    method="GET",
    action="read",
)

get_publication_version = register_operation_route(
    tai42_app,
    operation_metadata_of(operations.get_publication_version),
    door=API_PUBLICATIONS_DOOR.name,
    path=f"{_VERSIONS_PATH}/{{version}}",
    method="GET",
    action="read",
)

go_live = register_operation_route(
    tai42_app,
    operation_metadata_of(operations.go_live),
    door=API_PUBLICATIONS_DOOR.name,
    path=f"{_PUBLICATION_PATH}/live",
    method="POST",
    action="write",
)

rename_publication = register_operation_route(
    tai42_app,
    operation_metadata_of(operations.rename_publication),
    door=API_PUBLICATIONS_DOOR.name,
    path=f"{_PUBLICATION_PATH}/rename",
    method="POST",
    action="write",
)

save_publication_settings = register_operation_route(
    tai42_app,
    operation_metadata_of(operations.save_publication_settings),
    door=API_PUBLICATIONS_DOOR.name,
    path=f"{_PUBLICATION_PATH}/settings",
    method="PUT",
    context_extractor=_extract_settings,
    action="write",
)

share_publication = register_operation_route(
    tai42_app,
    operation_metadata_of(operations.share_publication),
    door=API_PUBLICATIONS_DOOR.name,
    path=f"{_PUBLICATION_PATH}/share",
    method="POST",
    action="write",
)

unshare_publication = register_operation_route(
    tai42_app,
    operation_metadata_of(operations.unshare_publication),
    door=API_PUBLICATIONS_DOOR.name,
    path=f"{_PUBLICATION_PATH}/unshare",
    method="POST",
    action="write",
)

get_publication_app = register_operation_route(
    tai42_app,
    operation_metadata_of(operations.get_publication_app),
    door=API_PUBLICATIONS_DOOR.name,
    path=f"{_PUBLICATION_PATH}/app",
    method="GET",
    action="read",
)

get_publishing = register_operation_route(
    tai42_app,
    operation_metadata_of(operations.get_publishing),
    door=API_PUBLISHING_DOOR.name,
    path="/api/publishing",
    method="GET",
    action="read",
)


class VersionUpload(PublishOptions):
    """A publish of the files uploaded in a multipart form."""

    file: list[bytes] = Field(
        min_length=1,
        description="The files, one part each; a part's filename is the path of its file in the version.",
    )


async def _publish_upload(name: str, request: Request) -> PublishedVersionView:
    """Publish the form's file parts, each at the path its filename gives; its text parts are the publish's options."""
    try:
        form = await request.form(max_files=math.inf)
    except (MultiPartException, HTTPException) as exc:
        raise BadRequestError("the upload is not a multipart form") from exc
    try:
        texts: dict[str, str] = {}
        files: list[UploadedFile] = []
        for field, part in form.multi_items():
            if isinstance(part, UploadFile):
                files.append(UploadedFile(path=part.filename or "", size=part.size or 0, read=part.read))
            else:
                texts[field] = part
        return await publish_upload(name, files, validate_body(PublishOptions, texts, "publish"))
    finally:
        await form.close()


async def _publish_named_source(name: str, request: Request) -> PublishedVersionView:
    sent = validate_body(VersionPublish, await read_json_object(request), "publish")
    return await operations.publish_version(name, **sent.model_dump())


@http_surface().custom_route(
    _VERSIONS_PATH,
    name=operation_metadata_of(operations.publish_version).name,
    door=API_PUBLICATIONS_DOOR.name,
    methods=["POST"],
    summary=operation_metadata_of(operations.publish_version).summary,
    tags=["publications"],
    request_model=VersionPublish,
    response_model=PublishedVersionView,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=True,
        error_statuses=(400, 401, 403, 404, 409, 413, 429, 500, 501, 503),
        success_status=201,
        max_body_bytes=_PUBLISH_MAX_BODY_BYTES,
        max_body_refusal=(
            f"the upload exceeds twice TAI_PUBLICATIONS_MAX_VERSION_BYTES ({_MAX_VERSION_BYTES}), "
            "the most a version's files and their framing may take"
        ),
        request_models_by_media_type={_MULTIPART: VersionUpload},
    ),
    action="write",
)
async def publish_version(request: Request) -> Response:
    """Publish a version from a session, from storage or from the files uploaded in the request."""
    name = request.path_params["name"]
    uploaded = request.headers.get("content-type", "").split(";", 1)[0].strip().lower() == _MULTIPART
    try:
        require_publishing()
        published = await (_publish_upload if uploaded else _publish_named_source)(name, request)
    except OperationError as exc:
        return JSONResponse({"error": exc.message, **exc.extra}, status_code=exc.status)
    return JSONResponse({"data": published.model_dump(mode="json")}, status_code=201)


attach_operation_route(operation_metadata_of(operations.publish_version), path=_VERSIONS_PATH, method="POST")


class TlsAsk(BaseModel):
    """The host a front door asks about."""

    domain: str = Field(description="The host a certificate is asked for.")


@http_surface().custom_route(
    "/api/publishing/tls-ask",
    door=TLS_ASK_DOOR.name,
    methods=["GET"],
    summary="Ask whether a custom domain is served",
    tags=["publications"],
    query_model=TlsAsk,
    response_model=None,
    no_body_reason="the status is the whole answer: 200 for a custom domain that is served, 404 for any other host",
    authed=False,
    declared=DeclaredRouteMetadata(
        reload_gated=False, reads_body=False, error_statuses=(404,), success_status=200, rate_limit_family="publishing"
    ),
)
async def tls_ask(request: Request) -> Response:
    """Answer 200 where the host is the custom domain of an enabled publication, else 404, each with no body."""
    served = await is_served_custom_domain(request.query_params.get("domain", ""))
    return Response(status_code=200 if served else 404)


__all__ = [
    "create_publication",
    "delete_publication",
    "get_publication",
    "get_publication_app",
    "get_publication_version",
    "get_publishing",
    "go_live",
    "list_publication_versions",
    "list_publications",
    "publish_version",
    "rename_publication",
    "save_publication_settings",
    "share_publication",
    "tls_ask",
    "unshare_publication",
]
