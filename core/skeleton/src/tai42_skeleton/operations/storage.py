"""Storage operations — the deployment content store (``/api/storage*``).

A thin skin over the registered :class:`~tai42_contract.storage.Storage` provider.
Storage is dead by default (the skeleton ships no provider); a backend registers
one as a manifest-loaded plugin. Every operation reads the provider through the
concrete storage facet (``instance.app.storage.provider``) and reports honestly
when none is installed — a loud ``501`` (``NoStorageProviderError``) rather than a
fabricated default (except ``storage_info``, which answers ``present: false``).

Every id or path input is a canonical store key, checked by the shared key guard
(``checked_store_key``) INSIDE the operation, so the MCP tool edge and the CLI get the
same ``400`` as the HTTP route; a mutating operation's key (``writable_store_key``) is also refused
on or under a place of the store its own doors alone write, the installed skills' ``.tai42-skills``.
Every operation that passes a path to the provider also maps the provider's boundary
``ValueError`` to a ``400``, never a ``500``.

Every object these ops reach is a stored file, an owned kind named by its ``resource_id``
(:mod:`tai42_skeleton.storage.ownership`), the template door's uploads among them: an upload of a
new id is a create, owned by the acting principal and private; an upload over a stored file is
its owner's edit, a delete its owner's act; a stat, a read and a download are reads of the file,
served to its owner while it is disabled and refused to a sharee; an object with no ownership
record is no stored file. ``list_resources`` is the op behind ``GET /api/storage/resources``; it
answers the stored files in the caller's reach. ``read_resource``
answers one object as a text, document or binary entry through the shared stored-entry
reader (``tai42_skeleton.storage.entries``). The write/delete ops
(``upload_resource``, ``delete_resource``, ``delete_dir``) mutate the store, so they
are ``destructive``.

**Fleet eviction:** the store these ops write is the one the template manager renders
from, and every worker holds per-id render state (compiled templates, ids storage
answered "not found" for). Each write or delete is made by the process that serves it, whether
or not it is a bus member, evicting that process's render state with it, then broadcast as the
``evict_template`` fleet op (``prefix`` for a directory delete), so every worker's next render
sees the write. An unconfirmed worker is logged loudly by the broadcast.
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel
from tai42_contract.doors import DoorDeclaration
from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError
from tai42_contract.storage import StoragePathConflictError
from tai42_contract.tools import TemplateRef

from tai42_skeleton.app import instance
from tai42_skeleton.app.bus.ops import EvictTemplate
from tai42_skeleton.operations._broadcast import broadcast_after_change
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
)
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    USE_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    share_record,
)
from tai42_skeleton.operations.response_models.storage import (
    DirDeleted,
    ResourceDeleted,
    ResourceList,
    ResourceStat,
    ResourceStored,
    StorageInfo,
    StoredEntry,
)
from tai42_skeleton.operations.storage_provider import require_storage_provider, storage_provider
from tai42_skeleton.operations.store_keys import checked_store_key, writable_store_key
from tai42_skeleton.operations.template_door import template_door
from tai42_skeleton.storage.entries import read_stored_entry
from tai42_skeleton.storage.file_renders import remove_files, write_file_readers
from tai42_skeleton.storage.ownership import (
    FILE_KIND,
    StoredFileOwnership,
    reached_file,
    stored_file_ownership,
)
from tai42_skeleton.storage.references import assert_templates_usable
from tai42_skeleton.storage.stored_files import (
    StoredFileRecordsRemovalError,
    delete_stored_file,
    delete_stored_files,
    path_conflict_refusal,
    remove_owners_files,
    replace_stored_file_record,
    store_refusal_as_bad_request,
    stored_files_in_reach,
    stored_files_under,
    write_stored_file,
)
from tai42_skeleton.template import ResourceManager
from tai42_skeleton.template.errors import NoStorageProviderError, PartialDirectoryDeleteError

#: The storage family's door: both storage routers serve this operation.
API_STORAGE_DOOR = DoorDeclaration(
    name="api:storage",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page="storage",
    owner=__name__,
)

_SURFACE_ROUTERS = (
    ("storage", "tai42_skeleton.routers.storage"),
    ("templates", "tai42_skeleton.routers.templates"),
)


class StorageUpload(BaseModel):
    """A storage upload: exactly one of ``content_text`` or ``content_base64`` supplies the content for ``id``.

    ``content_text`` is stored verbatim; ``content_base64`` is decoded to bytes.
    An id already a stored file is its owner's edit; an id held by an object that is no stored
    file is refused, as is an id under the platform's reserved prefix. A key it does not declare —
    an ownership field the platform writes among them — is refused.
    """

    id: str
    content_text: str | None = None
    content_base64: str | None = None


def _upload_write(
    manager: ResourceManager, resource_id: str, content_text: str | None, content_base64: str | None
) -> tuple[Callable[[], Awaitable[None]], str | None]:
    """The store write for a validated upload, the text verbatim, else the decoded base64 bytes; and the text it stores.

    Bytes that are not UTF-8 are no text: ``None``.
    Undecodable base64 is a ``400`` raised here, before anything is written.
    """
    if content_text is not None:
        return lambda: manager.upload_template(resource_id, content_text), content_text
    if content_base64 is None:
        raise AssertionError
    try:
        # ``binascii.Error`` (bad padding / alphabet) subclasses ``ValueError``.
        data = base64.b64decode(content_base64, validate=True)
    except ValueError as exc:
        raise BadRequestError(f"'content_base64' is not valid base64: {exc}") from exc
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    return lambda: manager.upload_bytes(resource_id, data), text


async def refuse_unusable_includes(manager: ResourceManager, resource_id: str, content: str) -> None:
    """Refuse with a ``400`` the write of ``content`` at ``resource_id`` where it names a text its writer may not use.

    The names are those ``content`` includes, extends or imports by a literal name, its own among
    them passed over. One out of the writer's reach and one not stored get one line,
    a disabled one its refusal.
    """
    included = sorted(manager.literal_includes(content) - {resource_id})
    await assert_templates_usable([TemplateRef(id=name, site="include") for name in included], BadRequestError)


def _content_disposition(filename: str) -> str:
    r"""A ``Content-Disposition: attachment`` header with an ASCII ``filename`` fallback and an RFC 8187 ``filename*``.

    Per RFC 6266 § 4.3 a recipient that understands ``filename*`` uses it and ignores
    ``filename``; older agents fall back to the ASCII ``filename``. The fallback is the
    control-stripped name with every non-ASCII character replaced by ``_`` and the
    quoted-string ``"``/``\\`` escaping kept; the ``filename*`` value percent-encodes
    every byte outside the RFC 8187 § 3.2.1 attr-char set (``urllib.parse.quote`` leaves
    the attr-char set literal via ``safe`` and percent-encodes the rest of the UTF-8 bytes).
    """
    sanitized = "".join(ch for ch in filename if ch >= " " and ch != "\x7f")
    ascii_fallback = "".join(ch if ord(ch) < 128 else "_" for ch in sanitized)
    ascii_fallback = ascii_fallback.replace("\\", "\\\\").replace('"', '\\"')
    ext_value = quote(sanitized, safe="!#$&+-.^_`|~")  # RFC 8187 § 3.2.1 attr-char set
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{ext_value}"


@operation(
    summary="Get the storage provider identity",
    tags=["storage", "templates"],
    response_model=StorageInfo,
)
async def storage_info() -> dict:
    """Report the registered provider's identity, or ``present: false`` when none is installed.

    A ``200``, so the UI renders the empty state without an error. ``surfaces`` names the
    management routers this deployment mounts (``storage``, ``templates``), so a caller
    never calls a door that is not served.
    """
    modules = instance.app.effective_router_modules()
    if modules is None:
        raise RuntimeError("storage_info needs a started deployment: no effective router set")
    surfaces = [surface for surface, module in _SURFACE_ROUTERS if module in modules]
    provider = storage_provider()
    if provider is None:
        return {"present": False, "provider": None, "module": None, "surfaces": surfaces}
    return {
        "present": True,
        "provider": type(provider).__name__,
        "module": type(provider).__module__,
        "surfaces": surfaces,
    }


@operation(
    summary="List storage resources",
    tags=["storage"],
    errors=[NoStorageProviderError, NotSupportedError],
    response_model=ResourceList,
)
async def list_resources() -> dict:
    """List the stored files in the caller's reach, sorted by id.

    Each row is the file's id and its ownership fields. The caller's reach is its own files,
    and the enabled ones shared with it while its role reads storage.
    """
    require_storage_provider()
    return {
        "resources": [{"id": key, **record.model_dump(mode="json")} for key, record in await stored_files_in_reach()]
    }


@operation(
    summary="Stat a storage resource",
    tags=["storage"],
    errors=[BadRequestError, NotFoundError, NoStorageProviderError, NotSupportedError, *USE_ERRORS],
    response_model=ResourceStat,
)
async def stat_resource(resource_id: str) -> dict:
    """Return the stored file's inferred content type, a read of the file; a missing object is a ``404``."""
    checked_store_key(resource_id)
    provider = require_storage_provider()
    await reached_file(resource_id, OwnershipAct.READ)
    try:
        stat = await provider.stat(resource_id)
    except FileNotFoundError as exc:
        raise NotFoundError(f"resource {resource_id!r} not found") from exc
    except ValueError as exc:
        # A provider-reported boundary violation is a client error (400), never a 500.
        raise BadRequestError(str(exc)) from exc
    return {"id": resource_id, "content_type": stat.content_type}


@operation(
    summary="Read a stored object as a text, document or binary entry",
    tags=["storage"],
    errors=[BadRequestError, NotFoundError, NoStorageProviderError, NotSupportedError, *USE_ERRORS],
    response_model=StoredEntry,
)
async def read_resource(resource_id: str) -> dict:
    """Read one stored object as an entry: ``text`` or ``document`` with its ``content``, else ``binary``.

    The kind and the content are the shared content classifier's. A binary object is
    classified from its size and at most two detection windows, never read whole. A
    refused text or document (over the size cap, not UTF-8, an extractor's failure) is
    a ``400``; a missing object a ``404``; no provider, or no ``files`` extra, a ``501``. A read
    of the stored file: served to its owner while it is disabled, refused to a sharee
    (``409 file <id> is disabled``), a ``404`` out of the caller's reach.
    """
    return await read_stored_entry(resource_id)


@operation(
    summary="Upload a storage resource",
    tags=["storage"],
    destructive=True,
    errors=[
        BadRequestError,
        ConflictError,
        NoStorageProviderError,
        NotSupportedError,
        OperationFailedError,
        *OWNER_ACT_ERRORS,
    ],
    request_model=StorageUpload,
    response_model=ResourceStored,
)
async def upload_resource(
    resource_id: str,
    content_text: str | None = None,
    content_base64: str | None = None,
) -> dict:
    """Store text OR base64-decoded bytes under ``resource_id``: a create, or the owner's edit.

    The type/shape validation the tool schema cannot express — a non-empty ``id``,
    exactly one content field, and each field's type — is enforced here so the MCP
    tool edge carries it too; the HTTP route's extractor passes the raw body through
    to the same checks. The stored id's render state is evicted fleet-wide. A new id is a
    create, owned by the acting principal and private; an id already a stored file is its
    owner's edit, which writes the object and leaves the record as it is; an id held by an object
    that is no stored file is a ``409``, writing nothing, as is the edit of a file shared with
    everyone that a deployment-wide configuration names (``file <id> cannot be edited — held by:``).
    An id under the platform's reserved prefix or the jq library's place is a ``400``, writing
    nothing. The write runs under the owner's
    standing read; a create claims the record before its object and leaves none when the object
    write is refused; one whose object write breaks off leaves the record, so the same upload or a
    delete of the id goes through. A record's key the provider refuses is a ``500``, the object
    removed, nothing stored, the refusal in the log. A text that includes, extends or imports by a
    literal name a file the writer may not use, or that is not stored, is a ``400`` naming each,
    storing nothing.
    """
    if not isinstance(resource_id, str) or not resource_id:
        raise BadRequestError("body must contain a non-empty string 'id'")
    writable_store_key(resource_id)

    if (content_text is None) == (content_base64 is None):
        raise BadRequestError("exactly one of 'content_text' or 'content_base64' is required")
    if content_text is not None and not isinstance(content_text, str):
        raise BadRequestError("'content_text' must be a string")
    if content_base64 is not None and not isinstance(content_base64, str):
        raise BadRequestError("'content_base64' must be a base64 string")

    require_storage_provider()
    manager = instance.app.storage.resource_manager
    write, text = _upload_write(manager, resource_id, content_text, content_base64)
    if text is not None:
        await refuse_unusable_includes(manager, resource_id, text)
    try:
        async with template_door():
            await broadcast_after_change(
                EvictTemplate(op="evict_template", path=resource_id),
                lambda: write_stored_file(resource_id, write, lambda: manager.remove_objects_unasked([resource_id])),
            )
    except StoragePathConflictError as exc:
        # An id cannot be both a file and a directory that still holds objects; the
        # provider names the ids in the way, beneath the id or a file above it.
        raise await path_conflict_refusal("store", resource_id, exc) from exc
    return {"id": resource_id, "stored": True}


@operation(
    summary="Delete a storage resource",
    tags=["storage"],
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
    response_model=ResourceDeleted,
)
async def delete_resource(resource_id: str) -> dict:
    """Remove one stored file, its owner's act; its render state is evicted fleet-wide.

    An object a stored object still names is refused with a ``409`` naming its holders. The
    file's ownership record goes with it; an object already absent is deleted with it. A file
    whose record is not as this delete read it when it acts — gone, or changed since — refuses
    the delete with a ``409`` naming it, nothing deleted. A delete whose object is gone but whose
    record's removal failed still fans the eviction out, then answers a ``500`` whose body is the
    masked error envelope; the record stays and a retry deletes it.
    """
    writable_store_key(resource_id)
    require_storage_provider()
    manager = instance.app.storage.resource_manager
    try:
        async with template_door():
            await broadcast_after_change(
                EvictTemplate(op="evict_template", path=resource_id),
                lambda: delete_stored_file(
                    resource_id, lambda standing: manager.delete_template(resource_id, standing=standing)
                ),
                publish_on_failure=(StoredFileRecordsRemovalError,),
            )
    except ValueError as exc:
        # A provider-reported boundary violation is a client error (400), never a 500.
        raise BadRequestError(str(exc)) from exc
    return {"id": resource_id, "deleted": True}


@operation(
    summary="Delete a storage directory",
    tags=["storage"],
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
    response_model=DirDeleted,
)
async def delete_dir(dir_path: str) -> dict:
    """Remove a directory subtree from the store; the render state under it is evicted fleet-wide.

    This worker evicts whatever the outcome once deletion begins. A failure before deletion
    begins — a missing directory (``404``), a rejected path (``400``), an object under it a
    stored object names (``409``), a holder that cannot be read (``500``) or a referee's own
    error, with its own status — broadcasts nothing. A failure once deletion may have begun
    leaves the store partially changed, so the eviction still fans out, then the delete answers a
    ``500`` whose body is the masked error envelope; each record the failure left stays and a
    retry deletes what is left.

    The directory's stored files are the caller's own under it, read from the records, each
    deleted as its owner's act; a file under it the caller may not delete is left as it is, and a
    directory holding none of the caller's files is a ``404``. Exactly those objects and their
    ownership records are deleted, on the records the listing read. A file whose record is not as
    this delete read it when it acts — gone, or changed since — refuses the delete with a ``409``
    naming it, nothing deleted.
    """
    writable_store_key(dir_path)
    require_storage_provider()
    await delete_stored_dir(dir_path, instance.app.storage.resource_manager)
    return {"dir": dir_path, "deleted": True}


async def remove_files_with_owner(owner: str, names: Sequence[str]) -> list[str]:
    """Remove each stored file of ``names`` that is ``owner``'s, whose account ends; answer the ids gone.

    One that is another's is left. No holder is asked.

    The render state is cleared fleet-wide, after a removal that failed part way too.
    """
    manager = instance.app.storage.resource_manager
    return await remove_files(lambda: remove_owners_files(owner, names, manager.remove_objects_unasked))


async def delete_stored_dir(dir_path: str, manager: ResourceManager) -> dict[str, Any]:
    """Delete the caller's stored files under ``dir_path`` with the directory's eviction; answer the fleet report.

    The directory delete both families serve; the store's failure phases are
    ``manager``'s :meth:`~tai42_skeleton.template.resource_manager.ResourceManager.delete_template_dir`'s.
    The store's refusal of the directory, a ``ValueError``, is a ``400`` in its words, nothing deleted.
    """
    files = await stored_files_under(dir_path)
    resource_ids = [resource_id for resource_id, _ in files]

    async def delete_objects(standing: AbstractAsyncContextManager[None]) -> None:
        async with store_refusal_as_bad_request():
            await manager.delete_template_dir(dir_path, resource_ids, standing=standing)

    async with template_door():
        _, report = await broadcast_after_change(
            EvictTemplate(op="evict_template", path=dir_path, prefix=True),
            lambda: delete_stored_files(files, delete_objects),
            publish_on_failure=(PartialDirectoryDeleteError, StoredFileRecordsRemovalError),
        )
    return report


async def _share_file(resource_id: str, share_with: ShareWith | None) -> SharedRecordView:
    writable_store_key(resource_id)
    as_read: list[StoredFileOwnership] = []

    async def read() -> StoredFileOwnership:
        ownership = await stored_file_ownership().get(resource_id)
        if ownership is None:
            raise RecordOutOfReachError(FILE_KIND, resource_id)
        as_read.append(ownership)
        return ownership

    async def write(updated: StoredFileOwnership) -> None:
        async def replace() -> None:
            await replace_stored_file_record(
                resource_id, as_read[-1], updated, act="unshare" if share_with is None else "share"
            )

        await write_file_readers(resource_id, replace)

    return await share_record(FILE_KIND, resource_id, share_with, read=read, write=write)


@operation(
    summary="Share a stored file",
    tags=["storage"],
    errors=[BadRequestError, ConflictError, NoStorageProviderError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=ShareRequest,
    response_model=SharedRecordView,
)
async def share_resource(resource_id: str, share_with: ShareWith) -> SharedRecordView:
    """Share the stored file ``resource_id`` with the principals named, or with ``*``, its owner's act.

    A file whose record is not as this share read it when it writes — gone, or changed since — is a
    ``409`` naming it, nothing written; so is a share with named principals of a file shared with
    everyone that a deployment-wide configuration names (``file <id> cannot be shared with named
    principals — held by:``).
    """
    return await _share_file(resource_id, share_with)


@operation(
    summary="Unshare a stored file",
    tags=["storage"],
    errors=[BadRequestError, ConflictError, NoStorageProviderError, NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=SharedRecordView,
)
async def unshare_resource(resource_id: str) -> SharedRecordView:
    """Return the stored file ``resource_id`` to private, its owner's act.

    A file whose record is not as this unshare read it when it writes — gone, or changed since — is
    a ``409`` naming it, nothing written; so is the unshare of a file shared with everyone that a
    deployment-wide configuration names (``file <id> cannot be unshared — held by:``).
    """
    return await _share_file(resource_id, None)
