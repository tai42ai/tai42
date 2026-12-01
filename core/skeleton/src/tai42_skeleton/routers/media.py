"""HTTP route of the media door — ``POST /api/media`` (AUTHED), under the sessions family's door ``api:sessions``.

One multipart file streamed through the media ingest chokepoint as a pending media the caller owns;
an input of the caller binds it by its id. Multipart is transport-shaped, so the route stays a
handler over :func:`tai42_skeleton.interactions.media_ingest.ingest_principal_media`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from pydantic import BaseModel
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.interactions import MediaSourceReadError, MediaStoreUnavailableError

from tai42_skeleton.app.http import http_surface
from tai42_skeleton.app.route_registry import DeclaredRouteMetadata
from tai42_skeleton.interactions.media_ingest import MediaOverCapError, MediaTypeRefusedError, ingest_principal_media
from tai42_skeleton.operations.sessions.doors import API_SESSIONS_DOOR
from tai42_skeleton.operations.sessions.session_views import caller

#: Bytes read per chunk of the uploaded file streamed into the chokepoint.
_READ_CHUNK_BYTES = 64 * 1024


class MediaUpload(BaseModel):
    """The media door's body: a multipart form with one file part."""


class MediaAccepted(BaseModel):
    """A media ingested pending: its id, its kind and its sniffed type."""

    media_id: str
    kind: str
    mime: str


def _error(message: str, status_code: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


async def _chunks(upload: UploadFile) -> AsyncIterator[bytes]:
    while chunk := await upload.read(_READ_CHUNK_BYTES):
        yield chunk


@http_surface().custom_route(
    "/api/media",
    door=API_SESSIONS_DOOR.name,
    methods=["POST"],
    summary="Upload a media for a session input",
    tags=["sessions"],
    request_model=MediaUpload,
    response_model=MediaAccepted,
    declared=DeclaredRouteMetadata(
        reload_gated=False, reads_body=True, error_statuses=(400, 401, 413, 415, 503), success_status=200
    ),
    action="write",
)
async def upload_media(request: Request) -> Response:
    """Ingest the one uploaded file as a pending media the caller owns and answer ``{media_id, kind, mime}``."""
    principal = caller()
    try:
        form = await request.form(max_files=1)
    except (MultiPartException, HTTPException) as exc:
        return _error(f"the upload is not a multipart form with one file: {exc}", 400)
    uploads = [value for _, value in form.multi_items() if isinstance(value, UploadFile)]
    if len(uploads) != 1:
        return _error("the upload carries no file", 400)
    upload = uploads[0]
    try:
        ingested = await ingest_principal_media(
            source=_chunks(upload),
            declared_mime=upload.content_type,
            filename=upload.filename,
            declared_size=upload.size,
            principal=principal,
        )
    except MediaOverCapError as exc:
        return _error(f"the file exceeds the media read bound ({exc.cap} bytes)", 413)
    except MediaTypeRefusedError as exc:
        return _error(f"{exc.mime} is not an accepted media type", 415)
    except MediaStoreUnavailableError as exc:
        return _error(str(exc), 503)
    except MediaSourceReadError as exc:
        return _error(str(exc), 400)
    finally:
        await form.close()
    return JSONResponse(
        {"data": {"media_id": ingested.media_id, "kind": ingested.item.kind.value, "mime": ingested.mime}}
    )


__all__ = ["MediaAccepted", "MediaUpload", "upload_media"]
