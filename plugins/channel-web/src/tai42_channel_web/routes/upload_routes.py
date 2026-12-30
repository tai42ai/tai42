"""The upload door: one multipart file per request, ingested PENDING through the seam.

A visitor uploads a file AHEAD of the message that will reference it. The bytes stream
through the ONE ``app.media`` ingest chokepoint with no owning message
(``origin.message_id=None``), so the item is held PENDING under the seam's pending TTL
until the send binds it (``routes/message_routes.py``). The door returns the minted
served-media id + same-origin reference; every ingest failure is a loud typed
``{error, code}`` refusal, never a silent drop.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping

from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException
from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.app import DeclaredRouteMetadata, tai42_app
from tai42_contract.interactions import (
    IngestedMedia,
    MediaOrigin,
    MediaSourceReadError,
    MediaStoreUnavailableError,
    MediaTooLargeError,
    MediaTypeNotAllowedError,
)
from tai42_kit.interactions import MediaIngestOwn, media_ingest_over

from tai42_channel_web.channel_door import CHANNEL_DOOR_NAME, CHANNEL_NAME
from tai42_channel_web.chat_settings import settings_over
from tai42_channel_web.routes.dtos import UploadAcceptedResponse, _clean_identity
from tai42_channel_web.routes.envelope import _error, _ok
from tai42_channel_web.routes.limits import UPLOAD_RATE_LIMIT_BUDGET, UPLOAD_RATE_LIMIT_FAMILY
from tai42_channel_web.routes.session_access import (
    _CROSS_ORIGIN,
    _CROSS_ORIGIN_CODE,
    _session_missing,
    _store_configured,
    _store_off,
    _token_session,
)
from tai42_channel_web.session import is_cross_origin, session_token
from tai42_channel_web.settings import web_settings
from tai42_channel_web.store.chat_settings import get_chat_settings

tai42_app.channels.declare_door(CHANNEL_NAME, __name__)

# The multipart framing around the file part, its boundary lines and headers, so a file of exactly
# the largest kind's cap still reaches the seam.
_UPLOAD_MULTIPART_OVERHEAD_BYTES = 16 * 1024

# Bytes read per ``UploadFile.read`` chunk streamed into the seam — the file is never
# read whole into memory.
_UPLOAD_READ_CHUNK_BYTES = 64 * 1024


def _uploads_chat(path_params: Mapping[str, str]) -> str:
    """The chat an upload's path names, in the form its session is bound to."""
    identity = path_params["identity"]
    return _clean_identity(identity) or identity


async def _upload_max_body_bytes(path_params: Mapping[str, str]) -> int:
    """The largest body the upload door reads for the chat its path names.

    The largest cap of any kind, the chat's own over the installation's, plus the framing; the seam
    holds the file to its own kind's cap. It is the installation's where no store holds the chat's
    settings: the door refuses that upload.
    """
    own = await get_chat_settings(_uploads_chat(path_params)) if _store_configured() else None
    media = media_ingest_over(None if own is None else own.media)
    return media.max_cap + _UPLOAD_MULTIPART_OVERHEAD_BYTES


_UPLOAD_DECLARED = DeclaredRouteMetadata(
    reload_gated=False,
    reads_body=True,
    error_statuses=(400, 401, 403, 413, 415, 501, 503),
    success_status=200,
    resolve_max_body_bytes=_upload_max_body_bytes,
    # Its own family, disjoint from the chat doors': an upload is a heavier cost class.
    rate_limit_family=UPLOAD_RATE_LIMIT_FAMILY,
    rate_limit_budget=UPLOAD_RATE_LIMIT_BUDGET,
)

# The rejection copy + machine code per ingest outcome (the page maps each code to its
# own inline copy). The door catches ONLY these seam errors; any other exception
# propagates.
_TOO_LARGE = "attachment is too large"
_TOO_LARGE_CODE = "media_too_large"
_TYPE_NOT_ALLOWED = "attachment type is not supported"
_TYPE_NOT_ALLOWED_CODE = "media_type_not_allowed"
_STORE_UNAVAILABLE = "attachment store is unavailable"
_STORE_UNAVAILABLE_CODE = "media_store_unavailable"
_READ_FAILED = "attachment upload could not be read"
_READ_FAILED_CODE = "media_read_failed"

# A part-parse failure, or a request carrying no file part at all.
_INVALID_UPLOAD = "invalid or missing upload"
_INVALID_UPLOAD_CODE = "invalid_upload"


async def _read_in_chunks(upload: UploadFile) -> AsyncIterator[bytes]:
    """Yield the uploaded file's bytes in bounded chunks, never reading it whole."""
    while True:
        chunk = await upload.read(_UPLOAD_READ_CHUNK_BYTES)
        if not chunk:
            break
        yield chunk


def _single_upload(form: FormData) -> UploadFile | None:
    """The one uploaded file part in the form, or ``None`` when the request carries none.

    The form is parsed with ``max_files=1``, so at most one file part is present.
    """
    uploads = [value for _, value in form.multi_items() if isinstance(value, UploadFile)]
    return uploads[0] if uploads else None


async def _ingest_upload(upload: UploadFile, address: str, own: MediaIngestOwn | None) -> IngestedMedia | Response:
    """Stream the file through the seam as PENDING media, or a mapped typed refusal.

    The item is ingested with no owning message (``message_id=None``), owned by
    ``(channel_id="web", participant_identity=address)`` and held under the seam's
    pending TTL until the send binds it. ``own`` is the chat's own media
    settings. Each seam error maps to its loud typed status: over-cap → 413,
    disallowed type → 415, no store → 503, unreadable source → 400.
    """
    origin = MediaOrigin(channel_id="web", participant_identity=address)
    try:
        return await tai42_app.media.ingest_media(
            source=_read_in_chunks(upload),
            kind_hint=None,
            declared_mime=upload.content_type,
            filename=upload.filename,
            declared_size=upload.size,
            origin=origin,
            own=own,
        )
    except MediaTooLargeError:
        return _error(_TOO_LARGE, 413, _TOO_LARGE_CODE)
    except MediaTypeNotAllowedError:
        return _error(_TYPE_NOT_ALLOWED, 415, _TYPE_NOT_ALLOWED_CODE)
    except MediaStoreUnavailableError:
        return _error(_STORE_UNAVAILABLE, 503, _STORE_UNAVAILABLE_CODE)
    except MediaSourceReadError:
        return _error(_READ_FAILED, 400, _READ_FAILED_CODE)


@tai42_app.http.custom_route(
    "/uploads/{identity}",
    door=CHANNEL_DOOR_NAME,
    methods=["POST"],
    summary="Upload one file the visitor attaches to a web chat message",
    tags=["channels"],
    response_model=UploadAcceptedResponse,
    declared=_UPLOAD_DECLARED,
)
async def web_uploads(request: Request) -> Response:
    """Ingest one uploaded file as PENDING media and return its served-media reference.

    Same session model as the message door: a cross-origin POST is 403, an unconfigured
    store 501, and a missing session on the chat the path names 401, before the body is
    read. The multipart body carries one file part; a part-parse failure or a request with
    no file part is 400 ``invalid_upload``. The file streams through the ingest
    seam PENDING (``message_id=None``); on success the door returns
    ``{media_id, kind, mime, size, filename, url}`` via ``_ok``, and each ingest failure is
    its own loud typed ``{error, code}`` refusal.
    """
    if is_cross_origin(request):
        return _error(_CROSS_ORIGIN, 403, _CROSS_ORIGIN_CODE)
    off = _store_off()
    if off is not None:
        return off
    identity = _uploads_chat(request.path_params)
    token = session_token(request, web_settings(), identity)
    if token is None:
        return _session_missing()
    own = await get_chat_settings(identity)
    registration = await _token_session(token, settings_over(own), identity)
    if isinstance(registration, Response):
        return registration
    try:
        form = await request.form(max_files=1, max_fields=8)
    except (MultiPartException, HTTPException):
        return _error(_INVALID_UPLOAD, 400, _INVALID_UPLOAD_CODE)
    try:
        upload = _single_upload(form)
        if upload is None:
            return _error(_INVALID_UPLOAD, 400, _INVALID_UPLOAD_CODE)
        result = await _ingest_upload(upload, registration.visitor_id, None if own is None else own.media)
        if isinstance(result, Response):
            return result
        return _ok(
            {
                "media_id": result.media_id,
                "kind": result.item.kind.value,
                "mime": result.mime,
                "size": result.size,
                "filename": result.item.filename,
                "url": result.item.url,
            }
        )
    finally:
        await form.close()


# A chat's name may hold a ``/``: it travels as ``%2F`` in its one segment.
tai42_app.http.use_raw_path_key(f"{tai42_app.http.mount_base()}/uploads")
