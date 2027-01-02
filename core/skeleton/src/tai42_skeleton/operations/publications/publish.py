"""The acts that change what a publication's address serves: a publish of new content, and going live with a version.

A publish takes its content whole before anything is written. A publish that fails once it writes takes back what it
wrote: its objects and, where it made the publication, the publication.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Sequence
from contextlib import asynccontextmanager, suppress
from typing import Annotated, Any, Final

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.app import tai42_app
from tai42_contract.errors import UnavailableError
from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError
from tai42_contract.publications import (
    PUBLICATION_KIND,
    PublicationSettings,
    PublicationVersionBody,
)
from tai42_contract.versioning.errors import DocumentVersionNotFoundError
from tai42_contract.versioning.models import DocumentVersion
from tai42_kit.utils.uncancellable_wait import finish_after_failure

from tai42_skeleton.interactions.asker_context import current_session_asker
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    LimitReachedError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
    PayloadTooLargeError,
)
from tai42_skeleton.operations.limits.effective import effective_limits
from tai42_skeleton.operations.ownership_acts import OWNER_ACT_ERRORS
from tai42_skeleton.operations.publications.create import new_publication
from tai42_skeleton.operations.publications.name_taken import name_taken
from tai42_skeleton.operations.publications.settings_checks import kind_names, refuse_unknown_kind
from tai42_skeleton.operations.publications.views import (
    PublicationView,
    PublishedVersionView,
    publication_view,
    published_version_view,
)
from tai42_skeleton.operations.versioning_gate import require_versioned_store
from tai42_skeleton.ownership.standing import creating_owner
from tai42_skeleton.publications.bodies import APP_KIND, content_body, empty_body
from tai42_skeleton.publications.kinds import page_kind
from tai42_skeleton.publications.ownership import publication_owner_write
from tai42_skeleton.publications.previews import may_publish_not_live
from tai42_skeleton.publications.reach import reached_publication, stored_publication
from tai42_skeleton.publications.sources import (
    TakenContent,
    UploadedFile,
    in_flight_together,
    take_from_session,
    take_from_storage,
    take_upload,
)
from tai42_skeleton.publications.store import PublicationRecord, publication_store
from tai42_skeleton.storage.stored_files import store_refusal_as_bad_request

_ONE_SOURCE: Final = "give one source: a session and a path, a stored file or folder, or uploaded files"

#: The longest a publish that failed waits for one of its takings back.
_TAKE_BACK_SECONDS: Final = 60.0

#: An app's start command, and the port it listens on, as a publish gives them.
_Start = Annotated[str | None, Field(min_length=1)]
_Port = Annotated[int | None, Field(ge=1, le=65535)]

#: The act that takes a publish's content, given the publication's kind and the person's limit on a version's bytes.
type _TakeContent = Callable[[str, int], Awaitable[TakenContent]]


class PublishOptions(BaseModel):
    """What a publish says beside its source.

    ``kind`` makes the publication where no publication has the name. ``start``, the start command, and ``port`` are
    an app's; one left out is the live version's.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    live: bool = True
    kind: str | None = None
    start: _Start = None
    port: _Port = None


class VersionPublish(PublishOptions):
    """A publish from a session, ``session`` and the ``path`` in its workspace, or from storage, ``stored``."""

    session: str | None = None
    path: str | None = None
    stored: str | None = None


class VersionGoLive(BaseModel):
    """The version that goes live."""

    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)


async def _owned_publication(name: str) -> PublicationRecord | None:
    """The caller's own publication ``name``, ``None`` where none has the name; another's name is a conflict."""
    try:
        return await reached_publication(name, OwnershipAct.NEW_VERSION)
    except RecordOutOfReachError as exc:
        with suppress(RecordOutOfReachError):
            await stored_publication(name)
            raise name_taken(name) from exc
        return None


def _kind_of(name: str, held: PublicationRecord | None, given: str | None) -> str:
    """The kind of the publication ``name``: the one it has, or the one ``given`` to make it with."""
    if held is not None:
        kind = held.live.body.kind
        if given is not None and given != kind:
            raise ConflictError(f"{name} is a {kind} publication", extra={"field": "kind"})
        return kind
    if given is None:
        raise BadRequestError(f"name the kind: {', '.join(kind_names())}", extra={"field": "kind"})
    refuse_unknown_kind(given)
    return given


def _refuse_page_kind(kind: str, options: PublishOptions) -> None:
    if page_kind(kind) is None:
        return
    if not options.live:
        raise BadRequestError(f"a {kind} publication has nothing to stage")
    raise BadRequestError(f"a {kind} publication takes no files; its content is its target")


def _start_and_port(
    kind: str, held: PublicationRecord | None, options: PublishOptions
) -> tuple[str | None, int | None]:
    """An app version's start command and port, each as given or the live version's; no other kind has them."""
    if kind != APP_KIND:
        if options.start is not None or options.port is not None:
            raise BadRequestError(f"a {kind} publication has no app")
        return None, None
    start, port = options.start, options.port
    if held is not None:
        start = held.live.body.start if start is None else start
        port = held.live.body.port if port is None else port
    if start is None or port is None:
        raise BadRequestError("an app needs a start command and a port")
    return start, port


@asynccontextmanager
async def _taken_back_on_failure(take_back: Callable[[], Coroutine[Any, Any, None]], what: str) -> AsyncIterator[None]:
    """Run the body; where it fails, or is cancelled, ``take_back`` what was written, then raise what ended it."""
    try:
        yield
    except BaseException as failed:
        await finish_after_failure(take_back(), failed, timeout_seconds=_TAKE_BACK_SECONDS, what=what)


async def _write_objects(objects: dict[str, bytes]) -> None:
    manager = tai42_app.storage.resource_manager
    async with store_refusal_as_bad_request():
        await in_flight_together(manager.upload_bytes(key, data) for key, data in objects.items())


async def _publish_first(
    name: str, empty: PublicationVersionBody, body: PublicationVersionBody, objects: dict[str, bytes], *, live: bool
) -> DocumentVersion:
    """Make the publication ``name`` with ``body``: its version 1, or its version 2 after ``empty`` where not live."""
    store = publication_store()

    async def take_back() -> None:
        await store.delete(name)
        await tai42_app.storage.resource_manager.remove_objects_unasked([*objects])

    await new_publication(name, body if live else empty, settings=PublicationSettings())
    async with _taken_back_on_failure(take_back, f"the removal of the publication {name}"):
        await _write_objects(objects)
        if live:
            return await store.version(name, 1)
        return await store.publish(name, body, live=False)


async def _publish_next(
    held: PublicationRecord, body: PublicationVersionBody, objects: dict[str, bytes], *, live: bool
) -> DocumentVersion:
    """Add ``body`` as the next version of the publication ``held``, its objects in place first."""
    store = publication_store()

    async def take_back() -> None:
        # A write that broke off may have landed: a version that stands keeps its files.
        if body.preview is None or await store.version_by_preview(held.document_id, body.preview) is None:
            await tai42_app.storage.resource_manager.remove_objects_unasked([*objects])

    async with _taken_back_on_failure(take_back, "the removal of the version's files"):
        await _write_objects(objects)
        async with publication_owner_write(held.name, OwnershipAct.NEW_VERSION):
            return await store.publish(held.name, body, live=live)


async def _publish(name: str, options: PublishOptions, take: _TakeContent) -> PublishedVersionView:
    """Publish what ``take`` takes into the publication ``name``, made here where no publication has the name."""
    require_versioned_store()
    held = await _owned_publication(name)
    kind = _kind_of(name, held, options.kind)
    _refuse_page_kind(kind, options)
    owner = creating_owner(PUBLICATION_KIND) if held is None else held.ownership.owner
    if not options.live and not await may_publish_not_live(owner):
        raise ForbiddenError("publishing without going live is not in your limits")
    start, port = _start_and_port(kind, held, options)
    limits = await effective_limits(owner)
    content = await take(kind, limits.values.max_publication_version_bytes)
    before = empty_body(kind) if held is None else held.live.body
    body = content_body(
        before,
        files=content.measure,
        source=content.source,
        environment=content.environment,
        start=start,
        port=port,
    )
    objects = content.objects(body)
    if held is None:
        version = await _publish_first(name, before, body, objects, live=options.live)
    else:
        version = await _publish_next(held, body, objects, live=options.live)
    return await published_version_view(await stored_publication(name), version)


_PUBLISH_ERRORS: Final = (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    LimitReachedError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
    PayloadTooLargeError,
    UnavailableError,
    *OWNER_ACT_ERRORS,
)


@operation(
    summary="Publish a version",
    tags=["publications"],
    errors=[*_PUBLISH_ERRORS],
    request_model=VersionPublish,
    response_model=PublishedVersionView,
)
async def publish_version(
    name: str,
    session: str | None = None,
    path: str | None = None,
    stored: str | None = None,
    live: bool = True,
    kind: str | None = None,
    start: _Start = None,
    port: _Port = None,
) -> PublishedVersionView:
    """Publish a new version of the publication ``name``, from a session's work or from storage.

    Give one source: ``session`` and ``path``, or ``stored``, a stored file's id or a folder of them. Inside a session,
    with neither ``session`` nor ``stored``, the version is published from the calling session, ``path`` relative to
    the workspace. A version is published from a folder or a file of the session's work, never the workspace itself or
    its .inbox. A folder's files stand at their paths below it, one file at its name.

    Where no publication has the name, give ``kind`` and the publication is made. An app needs ``start``, its start
    command, and ``port``, the port it listens on; left out, they are the live version's. An app is published from a
    folder, not one file: it gets the template's image and declared packages and the folder, at the same path as in
    the session; packages installed by hand in the session are not carried. The folder is replaced at every new
    version; an app keeps its data outside it, in /workspace/data or in the home.

    With ``live`` false visitors do not see the version until go_live makes it live; before that, look at a files or app
    version at its preview address. Needs the grant to publish without going live.
    """

    async def take(of_kind: str, limit: int) -> TakenContent:
        if stored is not None:
            if session is not None or path is not None:
                raise BadRequestError(_ONE_SOURCE)
            return await take_from_storage(stored, kind=of_kind, limit=limit)
        asker = current_session_asker()
        source = asker.session_id if session is None and asker is not None else session
        if source is None or path is None:
            raise BadRequestError(_ONE_SOURCE)
        return await take_from_session(source, path, kind=of_kind, limit=limit)

    sent = {"live": live, "kind": kind, "start": start, "port": port}
    return await _publish(name, validate_body(PublishOptions, sent, "publish"), take)


async def publish_upload(name: str, files: Sequence[UploadedFile], options: PublishOptions) -> PublishedVersionView:
    """Publish the ``files`` a request carries as a new version of the publication ``name``."""

    async def take(of_kind: str, limit: int) -> TakenContent:
        return await take_upload(files, kind=of_kind, limit=limit)

    return await _publish(name, options, take)


@operation(
    summary="Go live with a version",
    tags=["publications"],
    errors=[ConflictError, NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=VersionGoLive,
    response_model=PublicationView,
)
async def go_live(name: str, version: int) -> PublicationView:
    """Make an existing version of the publication ``name`` the one its address serves; no version is written.

    The version is one published without going live, or an older one.
    """
    require_versioned_store()
    async with publication_owner_write(name, OwnershipAct.NEW_VERSION):
        try:
            record = await publication_store().go_live(name, version)
        except DocumentVersionNotFoundError as exc:
            raise NotFoundError(f"publication {name} has no version {version}") from exc
    return await publication_view(record)


__all__ = ["PublishOptions", "VersionGoLive", "VersionPublish", "go_live", "publish_upload", "publish_version"]
