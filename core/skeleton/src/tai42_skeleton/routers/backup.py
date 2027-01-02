"""HTTP surface for the backup/restore feature — the Studio's backup UI doors.

AUTHED doors, three of them over the live ``tai42_app.backup`` registry (host sections plus
any a plugin registered), each running its subsystem's export/import through a thin
pair. A secret-bearing export stays behind this credential like the config-env surface.

- ``GET  /api/backup/sections`` — the registered sections as ``{name, secret}``.
- ``POST /api/backup/export`` — body ``{"sections": [names]}``. An unregistered
  section is a loud 400. The response is a downloadable JSON document; a section whose
  exporter raises, or whose payload has no JSON, lands under ``errors`` and is omitted from
  ``sections`` — never a 500, never a silent drop.
- ``POST /api/backup/import`` — body ``{"document", "sections"}``. ``version`` other than
  1 is a loud 400. Each selected section is imported and its report collected; unknown,
  absent, or failing sections carry an error without being a transport failure. Response
  is 200 ``{"data": {"ok", "sections"}}``.
- ``GET  /api/backup/publication-files`` — the published files, which the document does not
  hold, as a tar streamed object by object.
- ``POST /api/backup/publication-files?mode=skip|overwrite`` — body such a tar, read as it
  comes. Response is 200 ``{"data": {"written", "skipped", "refused"}}``.

``list_sections`` and ``import_backup`` are thin adapters over
``tai42_skeleton.operations.backup`` (import's envelope shape validated here at the HTTP
edge). The export door stays a handler because its body is the raw document (a saved
``.json`` is exactly what ``import`` consumes), not a ``{"data": ...}`` envelope; the two
archive doors do because theirs is a stream.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, RootModel
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_contract.errors import OperationError
from tai42_kit.doors import register_door
from tai42_kit.settings import NotConfiguredError
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.app.http import http_surface
from tai42_skeleton.app.route_registry.metadata import DeclaredRouteMetadata
from tai42_skeleton.backup.publication_files_archive import (
    PublicationFilesReport,
    import_publication_files,
    publication_files_archive,
)
from tai42_skeleton.backup.registry import BackupMode
from tai42_skeleton.backup.settings import backup_settings
from tai42_skeleton.operations.adapter import ParseRefusalError, parse_query, read_json_object, register_operation_route
from tai42_skeleton.operations.backup import _DOCUMENT_VERSION, _registered_section_names
from tai42_skeleton.operations.backup import import_backup as _import_backup_op
from tai42_skeleton.operations.backup import list_sections as _list_sections_op
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.storage_provider import require_storage_provider

#: The backup family's door.
API_BACKUP_DOOR = DoorDeclaration(
    name="api:backup",
    identity="caller",
    thread="one-shot",
    may_start=("tool-run",),
    studio_page=None,
    owner=__name__,
)
register_door(API_BACKUP_DOOR)

logger = logging.getLogger(__name__)


class BackupExport(BaseModel):
    """Export request — the backup section names to include."""

    sections: list[str]


class BackupExportDocument(BaseModel):
    """The export door's raw (non-enveloped) body — a downloadable backup document.

    ``sections`` maps each successfully exported section name to its exporter's
    payload (an arbitrary JSON value per section). ``errors`` maps a section whose
    exporter raised, or whose payload has no JSON, to its error message — a failing section
    lands here and is omitted from ``sections``, never a 500 and never a silent drop.
    """

    version: int
    created_at: str
    sections: dict[str, Any]
    errors: dict[str, str]


def _error(message: str, status_code: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


def _require_string_list(value: Any) -> list[str] | None:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return value


list_sections = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_sections_op),
    door=API_BACKUP_DOOR.name,
    path="/api/backup/sections",
    method="GET",
    action="read",
)


@http_surface().custom_route(
    "/api/backup/export",
    door=API_BACKUP_DOOR.name,
    methods=["POST"],
    summary="Export the named backup sections",
    tags=["backup"],
    request_model=BackupExport,
    response_model=BackupExportDocument,
    enveloped=False,
    action="fenced",
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=True,
        error_statuses=(400, 401, 500),
        success_status=200,
    ),
)
async def export_backup(request: Request) -> Response:
    """Export the requested backup ``sections`` as a downloadable JSON document.

    A section whose exporter fails or whose payload has no JSON is recorded under ``errors`` rather
    than aborting the export; a malformed request body or an unknown section name is a loud 400.
    """
    try:
        body = await read_json_object(request)
    except BadRequestError as exc:
        return _error(exc.message, 400)
    requested = _require_string_list(body.get("sections"))
    if requested is None:
        return _error("body must contain a list of section-name strings 'sections'", 400)

    registered = _registered_section_names()
    unknown = [name for name in requested if name not in registered]
    if unknown:
        return _error(f"unknown section(s): {', '.join(sorted(unknown))}", 400)

    sections: dict[str, bytes] = {}
    errors: dict[str, str] = {}
    for name in requested:
        try:
            sections[name] = _json(await tai42_app.backup.export_section(name))
        except Exception as exc:  # absent subsystem, a payload with no JSON — record, don't 500
            # Also logged, so a genuine exporter code bug is visible server-side.
            text = error_text(exc)
            logger.warning("backup export of section %r failed: %s", name, text, exc_info=True)
            errors[name] = text

    document = _json_object(
        {
            "version": _json(_DOCUMENT_VERSION),
            "created_at": _json(datetime.now(UTC).isoformat()),
            "sections": _json_object(sections),
            "errors": _json(errors),
        }
    )
    return Response(document, media_type="application/json", headers=_attachment("tai-backup", "json"))


def _attachment(name: str, extension: str) -> dict[str, str]:
    """The headers of a download saved as ``name``, the moment and ``extension``."""
    moment = datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ")
    return {"Content-Disposition": f'attachment; filename="{name}-{moment}.{extension}"'}


def _json(value: Any) -> bytes:
    """``value`` as compact UTF-8 JSON; raises for one that has none."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _json_object(members: dict[str, bytes]) -> bytes:
    """The JSON object of ``members``, each value JSON already: a section is rendered once, where it can be named."""
    return b"{" + b",".join(_json(name) + b":" + value for name, value in members.items()) + b"}"


async def _extract_import(request: Request) -> dict:
    """Parse + validate the import body into the operation's flat arguments.

    Yields the ``document``/``sections``/``mode`` arguments, rejecting a malformed envelope with a
    loud 400 (the document CONTENT is the operation's own validation).
    """
    body = await read_json_object(request)
    document = body.get("document")
    if not isinstance(document, dict):
        raise BadRequestError("body must contain the export document object 'document'") from None
    selected = _require_string_list(body.get("sections"))
    if selected is None:
        raise BadRequestError("body must contain a list of section-name strings 'sections'") from None
    # ``mode`` defaults to ``skip``; an unrecognized value is a loud 400, not a silent fallback.
    mode = body.get("mode", "skip")
    if mode not in ("skip", "overwrite"):
        raise BadRequestError("'mode' must be 'skip' or 'overwrite'") from None
    return {"document": document, "sections": selected, "mode": mode}


import_backup = register_operation_route(
    tai42_app,
    operation_metadata_of(_import_backup_op),
    door=API_BACKUP_DOOR.name,
    path="/api/backup/import",
    method="POST",
    context_extractor=_extract_import,
    action="fenced",
)


_PUBLICATION_FILES_PATH = "/api/backup/publication-files"
_TAR = "application/x-tar"

#: The archive import's body bound; read at the router's import, which every epoch build repeats after its
#: settings reset.
_MAX_ARCHIVE_BYTES = backup_settings().max_archive_bytes


class PublicationFilesArchive(RootModel[bytes]):
    """An archive import's body: the tar the export answered."""


class PublicationFilesImportQuery(BaseModel):
    """What an archive import does with an object that stands: ``skip`` leaves it, ``overwrite`` writes it."""

    mode: BackupMode = "skip"


@http_surface().custom_route(
    _PUBLICATION_FILES_PATH,
    door=API_BACKUP_DOOR.name,
    methods=["GET"],
    summary="Export the published files as a tar archive",
    tags=["backup"],
    response_model=None,
    no_body_reason="Published files export: a streamed tar archive",
    success_media_types={"GET": (_TAR,)},
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=False,
        error_statuses=(401, 501),
        success_status=200,
    ),
    action="fenced",
)
async def export_publication_files_archive(request: Request) -> Response:  # noqa: ARG001 - the server hands every route handler its request
    """Stream every publication's files as one tar, an entry per stored object at its key."""
    try:
        archive = await publication_files_archive(require_storage_provider())
    except OperationError as exc:
        return _error(exc.message, exc.status)
    except NotConfiguredError as exc:
        return _error(str(exc), 501)
    return StreamingResponse(archive, media_type=_TAR, headers=_attachment("tai-publication-files", "tar"))


@http_surface().custom_route(
    _PUBLICATION_FILES_PATH,
    door=API_BACKUP_DOOR.name,
    methods=["POST"],
    summary="Import an archive of published files",
    tags=["backup"],
    query_model=PublicationFilesImportQuery,
    response_model=PublicationFilesReport,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=True,
        error_statuses=(400, 401, 413, 422, 501),
        success_status=200,
        max_body_bytes=_MAX_ARCHIVE_BYTES,
        max_body_refusal=f"the archive exceeds TAI_BACKUP_MAX_ARCHIVE_BYTES ({_MAX_ARCHIVE_BYTES})",
        request_models_by_media_type={_TAR: PublicationFilesArchive},
    ),
    action="fenced",
)
async def import_publication_files_archive(request: Request) -> Response:
    """Write each entry of the body's tar at its key and report the entries written, skipped and refused."""
    try:
        query = parse_query(PublicationFilesImportQuery, request.query_params)
        report = await import_publication_files(require_storage_provider(), request.stream(), query["mode"])
    except ParseRefusalError as exc:
        return JSONResponse(exc.body, status_code=exc.status)
    except OperationError as exc:
        return _error(exc.message, exc.status)
    except NotConfiguredError as exc:
        return _error(str(exc), 501)
    return JSONResponse({"data": report.model_dump(mode="json")})
