"""Templates operations — the Studio templates surface (``/api/*template*``).

A thin skin over the app's resource manager (``tai42_app.storage.resource_manager``):

* ``list_templates`` — the ids of the stored files in the caller's reach.
* ``get_template`` — one stored file as a template entry, with its inferred input schema.
* ``upload_template`` — write a template: a create, or the owner's edit.
* ``delete_template`` — remove a stored template.
* ``render_template`` — render inline content OR a stored template with kwargs.
* ``clear_templates_cache`` — drop the compiled-template cache.

A template is a stored file (:mod:`tai42_skeleton.storage.ownership`), the same object the
storage door reaches under the same key, with its one ownership record: an upload of a new path
is a create owned by the acting principal and private, an upload over a stored file its owner's
edit, a delete its owner's act; a read of its entry is a read of the file, and a render — its
includes and the stored sources it loads among them — a use of each stored file it loads: one a
stored text includes by a literal name as that text's owner, any other as the acting principal. An
object with no ownership record is no template to these doors.

**Fleet eviction:** the compiled template is held in a per-worker cache, so a store
write on one worker leaves every sibling rendering the old body. Each write op writes
the store, then broadcasts an ``evict_template`` op (``clear_templates_cache`` broadcasts
``clear_template_cache``) over the worker bus with the same primitive the config reload
door uses, so every worker drops the stale compilation; the response embeds the per-worker
fleet report and an unconfirmed worker is logged loudly.

**Keys:** every template key is a canonical store key, checked by the shared key guard
(``checked_store_key``) INSIDE the operation, so the MCP tool and CLI edges get the same
``400`` as the HTTP route; a write or delete's key (``writable_store_key``) is also refused on or
under a place of the store its own doors alone write, the installed skills' ``.tai42-skills``.
"""

from __future__ import annotations

from jinja2 import TemplateError
from pydantic import BaseModel
from tai42_contract.app import tai42_app
from tai42_contract.storage import StoragePathConflictError
from tai42_contract.template import TemplatedText, TemplateNotFoundError, TemplateRenderError

from tai42_skeleton.app.bus.models import FleetResult
from tai42_skeleton.app.bus.ops import ClearTemplateCache, EvictTemplate
from tai42_skeleton.operations._broadcast import broadcast, broadcast_after_change, fleet_fanout
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
)
from tai42_skeleton.operations.ownership_acts import OWNER_ACT_ERRORS, USE_ERRORS
from tai42_skeleton.operations.response_models.shared import StringListResponse
from tai42_skeleton.operations.response_models.templates import (
    CacheClearResult,
    RenderedTemplate,
    TemplateDeleteResult,
    TemplateEntry,
    TemplateUploadResult,
)
from tai42_skeleton.operations.storage import delete_stored_dir, refuse_unusable_includes
from tai42_skeleton.operations.storage_provider import require_storage_provider
from tai42_skeleton.operations.store_keys import checked_store_key, writable_store_key
from tai42_skeleton.operations.template_door import template_door
from tai42_skeleton.storage.entries import read_stored_entry
from tai42_skeleton.storage.stored_files import (
    StoredFileRecordsRemovalError,
    delete_stored_file,
    path_conflict_refusal,
    stored_files_in_reach,
    write_stored_file,
)
from tai42_skeleton.template.errors import NoStorageProviderError


class TemplateFetch(BaseModel):
    """Read a stored object as a template entry by id."""

    template_id: str


class TemplateUpload(BaseModel):
    """Upload a template at ``path``: a create, or the owner's edit."""

    path: str
    content: str


class TemplateDelete(BaseModel):
    """Delete the template at ``path``."""

    path: str


class TemplateDirDelete(BaseModel):
    """Delete every stored template under the directory ``path``."""

    path: str


class TemplateRender(BaseModel):
    """Render the one authored ``text`` — inline ``content`` OR a stored ``id`` — on demand.

    ``text`` carries its own render ``kwargs``.
    """

    text: TemplatedText


@operation(
    summary="List templates",
    tags=["templates"],
    errors=[NoStorageProviderError, NotSupportedError],
    response_model=StringListResponse,
)
async def list_templates() -> list[str]:
    """List the ids of the stored files in the caller's reach, sorted."""
    require_storage_provider()
    return [resource_id for resource_id, _record in await stored_files_in_reach()]


@operation(
    summary="Read a stored object as a template entry with its inferred input schema",
    tags=["templates"],
    errors=[BadRequestError, NotFoundError, NoStorageProviderError, NotSupportedError, *USE_ERRORS],
    request_model=TemplateFetch,
    response_model=TemplateEntry,
)
async def get_template(template_id: str) -> dict:
    """Return one stored object as a template entry: the stored entry plus its inferred input schema.

    The entry is the shared stored-entry reader's (``text``, ``document`` or ``binary``), a read
    of the stored file.
    A text entry carries the schema inferred from its content; when the inference meets
    broken Jinja the entry is still served (``200``) with ``schema: null`` and the
    ``schema_error`` beside it. A document's extracted text and a binary object are not
    templates: their ``schema`` is ``null``.

    A missing object is a ``404``; a non-canonical key or a refused text or document
    (over the size cap, not UTF-8, an extractor's failure) a ``400``; no provider, or no
    ``files`` extra, a ``501``. When type inference cannot describe a template, the schema
    degrades to variable names carrying an ``x-tai42-inference: partial`` marker.
    """
    # A field-specific 400 for a blank/absent id, ahead of the lexical path guard, so
    # the message names ``template_id`` rather than the guard's generic ``path``.
    if not isinstance(template_id, str) or not template_id:
        raise BadRequestError("template_id must be a non-empty string")
    entry = await read_stored_entry(template_id)
    if entry["kind"] != "text":
        return {**entry, "schema": None}
    try:
        schema = await tai42_app.storage.resource_manager.get_template_schema(content=entry["content"])
    except TemplateError as exc:
        return {**entry, "schema": None, "schema_error": f"template error: {exc}"}
    return {**entry, "schema": schema, "schema_error": None}


@operation(
    summary="Upload a template",
    tags=["templates"],
    destructive=True,
    errors=[
        BadRequestError,
        ConflictError,
        NoStorageProviderError,
        NotSupportedError,
        OperationFailedError,
        *OWNER_ACT_ERRORS,
    ],
    request_model=TemplateUpload,
    response_model=TemplateUploadResult,
)
async def upload_template(path: str, content: str) -> dict:
    """Write ``content`` to the template store under ``path``: a create, or the owner's edit.

    The write target is guarded against a root escape before it reaches the store. A new path is
    a create, owned by the acting principal and private, its record claimed before its object; a
    path already a stored file is its owner's edit, which leaves the record as it is; a path held
    by an object that is no stored file is a ``409``, writing nothing, as is the edit of a file
    shared with everyone that a deployment-wide configuration names (``file <id> cannot be edited —
    held by:``). A path under the platform's reserved prefix or the jq library's place is a ``400``,
    writing nothing. A path the provider refuses (a key the
    store keeps for itself, content it cannot hold) is a ``400`` carrying the provider's words,
    writing nothing. A text that includes, extends or imports by a literal name a file the writer
    may not use, or that is not stored, is a ``400`` naming each, writing nothing. An upload that breaks
    off leaves the record of a new path, so the same upload or a delete of it goes through.

    A template id cannot also name a directory that still holds templates: an
    upload whose ``path`` collides with such a directory is refused with a ``409``
    naming the templates in the way the caller may read, so the caller deletes them first.

    The store write is a single durable act, but the compiled template is held in a
    per-worker cache: the write evicts this process's compiled entry with it, then a fleet
    ``evict_template`` broadcast makes every sibling drop its stale compilation. The response
    embeds the per-worker fleet report so a caller has deterministic proof the eviction
    propagated; an unconfirmed worker is logged loudly, matching the reload broadcast.
    """
    key = writable_store_key(path)
    if not isinstance(content, str):
        raise BadRequestError("content must be a string")
    manager = tai42_app.storage.resource_manager
    await refuse_unusable_includes(manager, key, content)
    try:
        async with template_door():
            _, report = await broadcast_after_change(
                EvictTemplate(op="evict_template", path=key),
                lambda: write_stored_file(
                    key,
                    lambda: manager.upload_template(path=key, content=content),
                    lambda: manager.remove_objects_unasked([key]),
                ),
            )
    except StoragePathConflictError as exc:
        raise await path_conflict_refusal("upload template", key, exc) from exc
    return {"path": key, "uploaded": True, "fanout": fleet_fanout(FleetResult.model_validate(report))}


@operation(
    summary="Delete a template",
    tags=["templates"],
    destructive=True,
    errors=[
        BadRequestError,
        ConflictError,
        NoStorageProviderError,
        NotSupportedError,
        OperationFailedError,
        *OWNER_ACT_ERRORS,
    ],
    request_model=TemplateDelete,
    response_model=TemplateDeleteResult,
)
async def delete_template(path: str) -> dict:
    """Delete the stored template at ``path``, its owner's act; its ownership record goes with it.

    With no storage provider the delete is a ``501``, nothing read. A path that is no stored file
    in the caller's reach is a ``404``; a stored file whose object is already absent is deleted
    with its record. A template a stored object still names is
    refused with a ``409`` naming its holders; a holder that cannot be read fails the delete with
    a ``500``.

    The store delete evicts this process's compiled entry with it, then a fleet
    ``evict_template`` broadcast makes every sibling drop its stale compilation; the
    response embeds the per-worker fleet report. A file whose record is not as this delete read
    it when it acts — gone, or changed since — refuses the delete with a ``409`` naming it,
    nothing deleted. A delete whose object is gone but whose record's removal failed still fans
    the eviction out, then answers a ``500`` whose body is the masked error envelope; the record
    stays and a retry deletes it.
    """
    key = writable_store_key(path)
    require_storage_provider()
    manager = tai42_app.storage.resource_manager
    async with template_door():
        _, report = await broadcast_after_change(
            EvictTemplate(op="evict_template", path=key),
            lambda: delete_stored_file(key, lambda standing: manager.delete_template(key, standing=standing)),
            publish_on_failure=(StoredFileRecordsRemovalError,),
        )
    return {"path": key, "deleted": True, "fanout": fleet_fanout(FleetResult.model_validate(report))}


@operation(
    summary="Delete a template directory",
    tags=["templates"],
    destructive=True,
    errors=[
        BadRequestError,
        ConflictError,
        NotFoundError,
        NoStorageProviderError,
        NotSupportedError,
        OperationFailedError,
        *OWNER_ACT_ERRORS,
    ],
    request_model=TemplateDirDelete,
    response_model=TemplateDeleteResult,
)
async def delete_template_dir(path: str) -> dict:
    """Delete the caller's stored templates under the directory ``path``, each its owner's act.

    With no storage provider the delete is a ``501``, nothing read.
    The directory's templates are the caller's stored files under it, read from the records; a
    file under it the caller may not delete is left as it is, and a directory holding none of the
    caller's files is a loud ``404``. The key guard refuses every spelling of the template root
    (``.``, ``a/..``) with a ``400``; every directory it admits (``....`` and ``" "`` among them) is
    a name, deleted like any other.
    A directory holding a template a stored object names is refused with a ``409`` naming every
    holder, deleting nothing. A file whose record is not as this delete read it when it acts —
    gone, or changed since — refuses the delete with a ``409`` naming it, nothing deleted. A
    failure once deletion may have begun still fans the eviction out, then the delete answers a
    ``500`` whose body is the masked error envelope; each record the failure left stays and a
    retry deletes what is left.
    """
    key = writable_store_key(path)
    require_storage_provider()
    fleet = FleetResult.model_validate(await delete_stored_dir(key, tai42_app.storage.resource_manager))
    return {"path": key, "deleted": True, "fanout": fleet_fanout(fleet)}


@operation(
    summary="Render a template",
    tags=["templates"],
    errors=[BadRequestError, NotFoundError, NoStorageProviderError, NotSupportedError, *USE_ERRORS],
    request_model=TemplateRender,
    response_model=RenderedTemplate,
)
async def render_template(text: TemplatedText) -> dict:
    """Render the one authored ``text`` — inline ``content`` OR a stored ``id`` — with its ``kwargs``.

    ``text`` carries EXACTLY ONE source: its own type refuses neither and both, so a
    caller supplying the wrong shape is a loud ``400`` at the edge. A stored ``id``, or an id
    the body includes, that names no stored template is a ``404`` naming it; any other text
    that cannot be rendered as authored (a body that does not parse or render — a syntax
    error, a construct the sandbox refuses, an undefined access — or a stored object that is
    not UTF-8 text) is author error → ``400``. The render is a use of each stored file it loads:
    one a stored text includes by a literal name as that text's owner, any other as the caller. One
    out of that reach answers as one not stored, a disabled one ``409 file <id> is disabled``.
    Genuine storage failures raise other types (``500``).
    """
    # A stored id is a caller-supplied logical key: run it through the containment guard
    # (which maps an escape to a loud 400) before it reaches the store.
    if text.id is not None:
        text = TemplatedText(id=checked_store_key(text.id), kwargs=text.kwargs)
    try:
        rendered = await tai42_app.storage.resource_manager.render_templated_text(text)
    except TemplateNotFoundError as exc:
        raise NotFoundError(f"text {exc}") from exc
    except TemplateRenderError as exc:
        raise BadRequestError(f"text {exc}") from exc
    return {"rendered": rendered}


@operation(summary="Clear the template render cache", tags=["templates"], response_model=CacheClearResult)
async def clear_templates_cache() -> dict:
    """Drop every compiled template from the render cache, fleet-wide.

    The manual escape hatch that pairs with the automatic per-key eviction: it
    broadcasts a ``clear_template_cache`` op so every worker cold-starts its compiled
    cache, not only the one that served this call. The response embeds the per-worker
    fleet report.
    """
    manager = tai42_app.storage.resource_manager

    async def _apply() -> None:
        manager.clear_cache()

    fleet = FleetResult.model_validate(
        await broadcast(ClearTemplateCache(op="clear_template_cache"), None, _apply),
    )
    return {"cleared": True, "fanout": fleet_fanout(fleet)}
