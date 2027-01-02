"""Tool-metadata operations — the folder tree + the per-tool organizational overlay.

The overlay is UNVERSIONED metadata over ANY tool in the namespace (native plugin
tools, presets, composed tools), keyed by tool name: a ``display_name``, a folder placement,
user ``tags``, a tri-state ``hidden`` override, and informational ``badges``. These
operations are the single
source of truth for the surface; the HTTP routes in ``routers/tool_meta.py`` are
thin adapters over them. Nothing here binds or rebinds a live tool — the overlay is
organizational, not behavioral — so no op is reload-gated and none fans out on the
worker bus.

Two doors carry the sharp rules:

* **Overlay upsert = MERGE-PATCH (RFC-7396).** A field ABSENT from the request is
  kept unchanged; a field PRESENT is written — including present-with-null, which
  CLEARS it (``display_name``/``folder_id``/``hidden`` back to their empty state, and
  ``hidden``'s cleared state is the tri-state NULL "defer to the plugin declaration").
  A present ``tags`` or ``badges`` array REPLACES that whole set (array values are
  atomic). A key that is no field and a value of the wrong type are refused, naming the
  field. A full-row replace is deliberately NOT offered — it would force every
  partial editor (a display-name+tags editor, the visibility control) to re-send
  baselines, and one missed field would silently wipe another surface's data.
* **A blank display_name is REFUSED loudly.** Any value empty AFTER ``strip()`` —
  ``""`` and whitespace-only alike — is rejected at the door; an accepted value is
  STORED stripped. The CLEAR operation is present-null, never a blank string. With
  blanks unstorable, the ``display_name ?? name`` fallback renders a real label
  everywhere (CLI and raw-API writers included), never an empty one.

The per-tool rows answer the caller's reach: the list holds the rows of the tools the
caller reaches, and a write or a delete over a name outside it is the call door's
``404 unknown tool: <name>``, whatever else the request carries. A write or a delete of the
row of a tool an owned record stands behind (a preset or a custom connector's tool, or an
extension branch of either) is an edit of that record, its owner's alone, disabled or not;
the list holds each row its caller may so edit too.

Folder mutations raise loudly: an unknown folder is a 404, a would-be cycle a 400, a
non-empty delete or a sibling-name collision a 409. A folder name is likewise
non-empty after strip and stored stripped.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, ValidationError
from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError
from tai42_contract.plugins import TAG_RE
from tai42_contract.tool_meta import (
    FolderCycleError,
    FolderNameConflictError,
    FolderNotEmptyError,
    FolderNotFoundError,
    FolderRecord,
    ToolMetaRecord,
)
from tai42_kit.db import component_store_configured
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.app import instance
from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.db.not_configured import not_configured_message
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError, NotSupportedError
from tai42_skeleton.operations.owned_tools import record_behind, records_behind
from tai42_skeleton.operations.response_models.tool_meta import FolderDeleted, ToolMetaDeleted, ToolMetaListView
from tai42_skeleton.ownership.check import check_act, records_permitting
from tai42_skeleton.tools.dispatch_gate import tools_in_reach
from tai42_skeleton.tools.registered import registered_tools

# The machine-readable code the tool-meta write OFF refusals carry when the overlay
# store is unconfigured; the message is rendered from the live binding at raise time.
# Hoisted so upsert / folder-create read one way.
_NOT_CONFIGURED_CODE = "tool-meta-not-configured"
_NOT_CONFIGURED_NOUN = "tool-metadata store"

# -- request models (the emitted spec's requestBody schemas) -----------------


def _known_badge(badge: str) -> str:
    """``badge`` in the charset its record demands, which the record itself checks only once stored."""
    if not TAG_RE.fullmatch(badge):
        raise ValueError(f"badge {badge!r} must match {TAG_RE.pattern}")
    return badge


class ToolMetaUpsert(BaseModel):
    """A merge-patch overlay edit.

    Only the fields PRESENT in the request are written; a present-null clears (``hidden: null``
    writes the tri-state defer state); a present ``tags`` array replaces the whole set. Absent
    fields are unchanged — there is no full-row replace.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    display_name: str | None = None
    folder_id: str | None = None
    tags: list[str] = []
    hidden: bool | None = None
    badges: list[Annotated[str, AfterValidator(_known_badge)]] = []


class FolderCreate(BaseModel):
    """A folder-creation request — a ``name`` and an optional ``parent_id`` (``null`` = a root folder)."""

    name: str
    parent_id: str | None = None


class FolderRename(BaseModel):
    """A folder-rename request — the new ``name``."""

    name: str


class FolderMove(BaseModel):
    """A folder-move request — the new ``parent_id`` (``null`` = move to root)."""

    parent_id: str | None = None


# -- display-name / folder-name normalization --------------------------------


def _clean_label(value: str, field: str) -> str:
    """A non-empty label, stored stripped.

    Any value empty after ``strip()`` is a loud 400 — the ``display_name ?? name`` fallback must
    never render an empty label, and a folder must never be nameless.
    """
    cleaned = value.strip()
    if not cleaned:
        raise BadRequestError(f"{field} must not be blank")
    return cleaned


# -- overlay -----------------------------------------------------------------


def _read_patch(patch: dict[str, Any]) -> dict[str, Any]:
    """The fields ``patch`` carries, checked; a patch of none, an unknown key or a mistyped value is a 400."""
    try:
        fields = ToolMetaUpsert.model_validate(patch).model_dump(exclude_unset=True)
    except ValidationError as exc:
        raise BadRequestError(f"invalid tool overlay: {refusals_text(ToolMetaUpsert, exc, given=patch)}") from exc
    if not fields:
        raise BadRequestError(f"provide at least one of {list(ToolMetaUpsert.model_fields)}")
    if fields.get("display_name") is not None:
        fields["display_name"] = _clean_label(fields["display_name"], "display_name")
    return fields


async def _rows_shown(tool_names: Iterable[str]) -> set[str]:
    """The names among ``tool_names`` whose row the caller reads: the tools they reach, and those they may edit."""
    bound = await registered_tools(instance.app, tool_names)
    reached = await tools_in_reach(instance.app, bound)
    behind = await records_behind(bound - reached)
    standing = [(tool, record) for tool, record in behind.items() if record is not None]
    editable = await records_permitting(standing, OwnershipAct.EDIT)
    return reached | {tool for tool, _ in editable}


async def _require_editable(tool_name: str) -> None:
    """Refuse a write of ``tool_name``'s row the caller may not make.

    A tool an owned record stands behind asks for an edit of that record, whose refusal is given only to a
    caller who reaches the tool. A tool nobody owns asks for the reach alone. A name outside the caller's
    reach is refused as the call door refuses it.
    """
    refused: RecordOutOfReachError | None = None
    try:
        behind = await record_behind(tool_name)
        if behind is not None:
            name, record = behind
            await check_act(record, OwnershipAct.EDIT, name=name)
            return
    except RecordOutOfReachError as exc:
        refused = exc
    if tool_name not in await tools_in_reach(instance.app, await registered_tools(instance.app, [tool_name])):
        raise NotFoundError(f"unknown tool: {tool_name}")
    if refused is not None:
        raise refused


@operation(summary="List the tool-metadata overlay", tags=["tool_meta"], response_model=ToolMetaListView)
async def list_tool_meta() -> dict[str, Any]:
    """The overlay in one read: every folder (the flat tree) plus the row of every tool in the caller's reach.

    The row of a preset or of a custom connector's tool, or of a branch of either, is its owner's to read
    while it is disabled too.
    The UI builds the tree and merges the rows against the live tool list client-side.
    """
    # OFF gate: with no overlay store the honest answer is the empty overlay — the
    # UI degrades perfectly on empty. No store touched.
    if not component_store_configured(SKELETON_COMPONENT):
        return {"folders": [], "meta": []}
    store = instance.app.tool_meta.store
    folders = await store.list_folders()
    rows = await store.list_meta()
    shown = await _rows_shown(row.tool_name for row in rows)
    return {
        "folders": [folder.model_dump() for folder in folders],
        "meta": [row.model_dump() for row in rows if row.tool_name in shown],
    }


@operation(
    summary="Upsert a tool's overlay",
    tags=["tool_meta"],
    destructive=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError, RecordOutOfReachError],
    request_model=ToolMetaUpsert,
    response_model=ToolMetaRecord,
)
async def upsert_tool_meta(tool_name: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Merge-patch the overlay row for ``tool_name`` (create it if absent).

    ``patch`` holds ONLY the fields the caller sent, at least one of ``display_name``, ``folder_id``,
    ``tags``, ``hidden`` and ``badges``; each is applied over the current row (or
    the empty defaults when none exists), absent fields unchanged. A blank
    ``display_name`` is refused; a present-null clears; a present ``tags`` or
    ``badges`` array replaces that set. An unknown field, a value of the wrong type and an unknown
    ``folder_id`` are each a loud 400; a tool outside the caller's reach is a 404. The row of a
    preset or of a custom connector's tool, or of a branch of either, is written by the owner of the
    preset or the connector alone, to anyone else a 404.
    """
    # OFF gate: a write needs the store — refuse with a named, machine-readable
    # reason rather than reaching for an absent Postgres.
    if not component_store_configured(SKELETON_COMPONENT):
        raise NotSupportedError(not_configured_message(_NOT_CONFIGURED_NOUN), extra={"code": _NOT_CONFIGURED_CODE})
    await _require_editable(tool_name)
    fields = _read_patch(patch)
    try:
        record = await instance.app.tool_meta.store.merge_meta(tool_name, patch=fields)
    except FolderNotFoundError as exc:
        raise BadRequestError(f"folder {fields.get('folder_id')!r} does not exist") from exc
    return record.model_dump()


@operation(
    summary="Delete a tool's overlay row",
    tags=["tool_meta"],
    destructive=True,
    errors=[NotFoundError, RecordOutOfReachError],
    response_model=ToolMetaDeleted,
)
async def delete_tool_meta(tool_name: str) -> dict[str, Any]:
    """Drop the overlay row for ``tool_name``.

    Idempotent — deleting a tool with no row is a no-op, not an error (most tools never own one).
    A tool outside the caller's reach is a 404. The row of a preset or of a custom
    connector's tool, or of a branch of either, is dropped by the owner of the preset or the connector
    alone, to anyone else a 404.
    """
    # OFF gate: with no store there is no row to drop — the same idempotent success
    # the documented no-op contract already answers, no store touched.
    if not component_store_configured(SKELETON_COMPONENT):
        return {"tool_name": tool_name, "deleted": True}
    await _require_editable(tool_name)
    await instance.app.tool_meta.store.delete_meta(tool_name)
    return {"tool_name": tool_name, "deleted": True}


# -- folders -----------------------------------------------------------------


@operation(
    summary="Create a folder",
    tags=["tool_meta"],
    destructive=True,
    errors=[BadRequestError, ConflictError, NotSupportedError],
    request_model=FolderCreate,
    response_model=FolderRecord,
)
async def create_folder(name: str, parent_id: str | None = None) -> dict[str, Any]:
    """Create a folder under ``parent_id`` (``null`` = a root folder).

    A blank name is a 400, an unknown ``parent_id`` a 400, and a sibling already holding the name a 409.
    """
    # OFF gate: a write needs the store — refuse with a named, machine-readable
    # reason rather than reaching for an absent Postgres.
    if not component_store_configured(SKELETON_COMPONENT):
        raise NotSupportedError(not_configured_message(_NOT_CONFIGURED_NOUN), extra={"code": _NOT_CONFIGURED_CODE})
    clean = _clean_label(name, "name")
    try:
        folder = await instance.app.tool_meta.store.create_folder(clean, parent_id)
    except FolderNotFoundError as exc:
        raise BadRequestError(f"parent folder {parent_id!r} does not exist") from exc
    except FolderNameConflictError as exc:
        raise ConflictError(str(exc)) from exc
    return folder.model_dump()


async def resolve_folder_path(path: str) -> str | None:
    """Resolve a ``/``-style folder ``path`` to its leaf ``folder_id``, creating missing segments along the way.

    Resolution runs against the id-keyed tool_meta folder tree. Each segment is a
    folder ``name`` under the running parent — an existing sibling of that name is reused, a
    missing one created through ``create_folder(name, parent_id)``. Callers store the returned
    leaf id, never a raw path string. Every RAW segment is run through ``_clean_label``, so a
    blank segment (``"a//b"``) or a path that names no real folder (``""`` / ``"///"``) is a
    LOUD authoring error — never a silently dropped segment or a silent no-op.

    Concurrency-safe: ``tool_folders`` carries ``UNIQUE NULLS NOT DISTINCT (parent_id, name)``,
    so when a sibling worker (a parallel ``--workers N`` boot resolving the same seed path)
    creates a segment between this resolver's ``list_folders`` read and its own create, the
    losing create raises :class:`FolderNameConflictError`. That is not a failure here — it means
    the sibling already made the folder this path needs — so re-read the folders and reuse the
    winning sibling's id for that segment. Concurrent resolvers on the same fresh path converge
    on ONE folder id, none raises.
    """
    store = instance.app.tool_meta.store
    children: dict[tuple[str | None, str], str] = {
        (folder.parent_id, folder.name): folder.id for folder in await store.list_folders()
    }
    parent_id: str | None = None
    for segment in path.split("/"):
        clean = _clean_label(segment, "folder path segment")
        leaf = children.get((parent_id, clean))
        if leaf is None:
            try:
                leaf = (await store.create_folder(clean, parent_id)).id
            except FolderNameConflictError:
                # A sibling won the race for this segment between our read and create — reuse
                # the folder it committed. Re-read the tree so this and later segments resolve
                # against the sibling's now-present rows.
                children = {(folder.parent_id, folder.name): folder.id for folder in await store.list_folders()}
                leaf = children[(parent_id, clean)]
            else:
                children[(parent_id, clean)] = leaf
        parent_id = leaf
    return parent_id


@operation(
    summary="Rename a folder",
    tags=["tool_meta"],
    destructive=True,
    errors=[BadRequestError, ConflictError, NotFoundError],
    request_model=FolderRename,
    response_model=FolderRecord,
)
async def rename_folder(folder_id: str, name: str) -> dict[str, Any]:
    """Rename a folder in place.

    A blank name is a 400, an unknown folder a 404, and a sibling collision a 409.
    """
    # OFF gate: with no store no folder can exist — a 404 byte-identical to the
    # genuine miss below, so the door is no oracle for the store's absence.
    if not component_store_configured(SKELETON_COMPONENT):
        raise NotFoundError(f"folder {folder_id!r} not found")
    clean = _clean_label(name, "name")
    try:
        folder = await instance.app.tool_meta.store.rename_folder(folder_id, clean)
    except FolderNotFoundError as exc:
        raise NotFoundError(f"folder {folder_id!r} not found") from exc
    except FolderNameConflictError as exc:
        raise ConflictError(str(exc)) from exc
    return folder.model_dump()


@operation(
    summary="Move a folder",
    tags=["tool_meta"],
    destructive=True,
    errors=[BadRequestError, ConflictError, NotFoundError],
    request_model=FolderMove,
    response_model=FolderRecord,
)
async def move_folder(folder_id: str, parent_id: str | None = None) -> dict[str, Any]:
    """Re-parent a folder (``null`` = move to root).

    An unknown folder or parent is a 404, a move that would form a cycle a 400, and a sibling
    collision at the destination a 409.
    """
    # OFF gate: with no store no folder can exist — a 404 byte-identical to the
    # genuine folder-miss below (``FolderNotFoundError(folder_id)`` renders the same
    # text), so the door is no oracle.
    if not component_store_configured(SKELETON_COMPONENT):
        raise NotFoundError(f"folder {folder_id!r} not found")
    try:
        folder = await instance.app.tool_meta.store.move_folder(folder_id, parent_id)
    except FolderCycleError as exc:
        raise BadRequestError(str(exc)) from exc
    except FolderNotFoundError as exc:
        raise NotFoundError(str(exc)) from exc
    except FolderNameConflictError as exc:
        raise ConflictError(str(exc)) from exc
    return folder.model_dump()


@operation(
    summary="Delete a folder",
    tags=["tool_meta"],
    destructive=True,
    errors=[ConflictError, NotFoundError],
    response_model=FolderDeleted,
)
async def delete_folder(folder_id: str) -> dict[str, Any]:
    """Delete an EMPTY folder.

    An unknown folder is a 404; a folder still holding subfolders or overlay rows is a 409 (empty it first).
    """
    # OFF gate: with no store no folder can exist — a 404 byte-identical to the
    # genuine miss below, so the door is no oracle for the store's absence.
    if not component_store_configured(SKELETON_COMPONENT):
        raise NotFoundError(f"folder {folder_id!r} not found")
    try:
        await instance.app.tool_meta.store.delete_folder(folder_id)
    except FolderNotEmptyError as exc:
        raise ConflictError(str(exc)) from exc
    except FolderNotFoundError as exc:
        raise NotFoundError(f"folder {folder_id!r} not found") from exc
    return {"folder_id": folder_id, "deleted": True}
