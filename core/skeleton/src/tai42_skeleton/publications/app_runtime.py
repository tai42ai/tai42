"""A published app brought up on a lane for the request that asks for it.

One worker brings a lane up at a time, under the lane's hold, in a task of its own that no visitor's leaving
ends. Every other request on the lane waits for the hold's end and is answered by the outcome it left in the
lane's row.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind, UnavailableError
from tai42_contract.publications import PublicationSettings, PublicationVersionBody
from tai42_contract.sandbox import (
    SandboxSession,
    SandboxSessionInfo,
    SandboxSessionNotFoundError,
    SandboxWorkspaceHeldError,
)
from tai42_contract.sandbox.models import PreparedEnvironment
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.operations.storage_provider import require_storage_provider
from tai42_skeleton.publications.app_lanes import read_start_output, workspace_key
from tai42_skeleton.publications.app_process import end_start, fill_folder, port_answers, run_start, start_is_running
from tai42_skeleton.publications.app_rows import (
    AppRow,
    Lane,
    LaneHold,
    LaneHoldLostError,
    LastStart,
    StartOutcome,
    app_rows,
)
from tai42_skeleton.publications.app_spec import app_session_spec
from tai42_skeleton.publications.bodies import read_body
from tai42_skeleton.publications.places import app_archive_key
from tai42_skeleton.publications.settings import publications_settings
from tai42_skeleton.publications.store import PublicationRecord, publication_store
from tai42_skeleton.sandbox.workspace_session import settled_session

logger = logging.getLogger(__name__)

# Between two reads of a lane another request is bringing up.
_WAIT_SECONDS: Final = 0.2

# Between two looks at a start that does not answer yet.
_LOOK_SECONDS: Final = 1.0

# The starts this worker is making; the loop itself keeps no task alive.
_starts: set[asyncio.Task[StartOutcome | None]] = set()


@dataclass(frozen=True)
class LaneVersion:
    """The version a lane is to run, under the publication's settings.

    ``folder`` is where its files stand below the sandbox's workspace, ``archive`` the key of their tar in storage.
    """

    record: PublicationRecord
    settings: PublicationSettings
    lane: Lane
    number: int
    body: PublicationVersionBody
    environment: PreparedEnvironment
    start: str
    port: int
    folder: str
    archive: str


@dataclass(frozen=True)
class AppUp:
    """Where a request to an app goes: the lane's sandbox session and the app's port in it.

    ``started_at`` is the last start's time as the request read it.
    """

    session: SandboxSession
    port: int
    started_at: datetime | None


class AppDidNotStartError(Exception):
    """An app's start ended without listening on its port, or did not answer in time."""

    __tai_error_kind__ = ErrorKind.UPSTREAM_ERROR


class AppUnavailableError(UnavailableError):
    """An app's sandbox could not be prepared, created, woken or filled."""


def lane_version(
    record: PublicationRecord, settings: PublicationSettings, lane: Lane, *, number: int, body: PublicationVersionBody
) -> LaneVersion:
    """Version ``number`` of the app ``record``, its content ``body``, on ``lane``; one with no content is refused.

    Raises:
        ValueError: The version is no app's, or has no content.
    """
    if body.preview is None or body.environment is None or body.start is None or body.port is None:
        raise ValueError(f"version {number} of publication {record.name} has no app to run")
    return LaneVersion(
        record=record,
        settings=settings,
        lane=lane,
        number=number,
        body=body,
        environment=body.environment,
        start=body.start,
        port=body.port,
        folder=_folder_of(body),
        archive=app_archive_key(body.store, body.preview),
    )


async def app_up(app: LaneVersion) -> AppUp:
    """Where a request to ``app`` goes, its sandbox's idle time started anew.

    A lane that does not hold the version is brought up first, and one being brought up is waited for. A lane that
    holds it is not looked into: its sandbox may sleep and its port be closed, which the request's own connection
    tells (:func:`app_up_again`).

    Raises:
        AppDidNotStartError: The start this request made or waited for failed.
        UnavailableError: The sandbox could not be brought up (:class:`AppUnavailableError`), or the start was taken
            over.
        RecordOutOfReachError: The publication is gone.
    """
    while True:
        row = await app_rows().get(app.record.document_id, app.lane) or AppRow()
        session = await _touched_session(row, app)
        if session is not None:
            return AppUp(session, app.port, row.started_at)
        await _bring_up(app, seen=row.started_at)


async def app_up_again(app: LaneVersion, closed: AppUp) -> AppUp:
    """Where a request to ``app`` goes after its connection to ``closed`` found no port open or no sandbox up.

    The app is started again, unless a start has ended since ``closed`` was read. Raises as :func:`app_up` does.
    """
    await _bring_up(app, seen=closed.started_at)
    return await app_up(app)


async def _touched_session(row: AppRow, app: LaneVersion) -> SandboxSession | None:
    """The sandbox of a lane that holds ``app``, touched; ``None`` where the lane does not, or its sandbox is gone."""
    if row.starting or row.session is None or row.held_version != app.number or not _holds_profile(row, app):
        return None
    try:
        session = await tai42_app.sandboxes.require_sandbox().get_session(row.session)
        await session.touch()
    except SandboxSessionNotFoundError:
        return None
    return session


def _holds_profile(row: AppRow, app: LaneVersion) -> bool:
    return row.held_profile == app.settings.sandbox_profile


async def _bring_up(app: LaneVersion, *, seen: datetime | None) -> None:
    """Start ``app``, or wait for the start another request is making; a start that failed raises.

    ``seen`` is the last start's time as the request read it: one that ended since is this request's answer.
    """
    hold = await app_rows().take_hold(app.record.document_id, app.lane)
    outcome = await _hold_ended(app) if hold is None else await _start_apart(app, hold, seen)
    if outcome == "start_failed":
        raise AppDidNotStartError(f"the {app.lane} app of publication {app.record.name} did not start")
    if outcome == "sandbox_failed":
        raise AppUnavailableError(f"the {app.lane} app of publication {app.record.name} has no sandbox up")


async def _hold_ended(app: LaneVersion) -> StartOutcome | None:
    """The outcome of the lane's last start once no hold stands on it; a hold may end with no start of its own."""
    while True:
        row = await app_rows().get(app.record.document_id, app.lane) or AppRow()
        if not row.starting:
            return row.start_outcome
        await asyncio.sleep(_WAIT_SECONDS)


async def _start_apart(app: LaneVersion, hold: LaneHold, seen: datetime | None) -> StartOutcome | None:
    """Start ``app`` in a task of its own, which goes on where this request is cancelled."""
    task = spawn_root_task(_start_under(hold, app, seen), name=f"app-start-{app.record.document_id}-{app.lane}")
    _starts.add(task)
    task.add_done_callback(_start_done)
    return await asyncio.shield(task)


def _start_done(task: asyncio.Task[StartOutcome | None]) -> None:
    """Let the start go; one that ended with no outcome is logged, since its request may have left."""
    _starts.discard(task)
    if not task.cancelled() and (failed := task.exception()) is not None:
        logger.error("publications: %s ended with no outcome", task.get_name(), exc_info=failed)


async def _start_under(hold: LaneHold, app: LaneVersion, seen: datetime | None) -> StartOutcome | None:
    """Start ``app`` under ``hold`` and answer the outcome, or that of a start that ended since the one ``seen``.

    The hold is kept until it is released with the start's end; a hold that is lost ends the start.
    """
    async with hold.kept():
        row = await app_rows().get(app.record.document_id, app.lane)
        if row is None:
            raise LaneHoldLostError(app.record.document_id, app.lane)
        if row.started_at != seen:
            await hold.let_go()
            return row.start_outcome
        start = await _start(app, hold, row)
        # Released before the renewal is stopped: a renewal cut short may have moved the hold's moment unseen.
        await hold.release(start)
    return start.outcome


async def _start(app: LaneVersion, hold: LaneHold, row: AppRow) -> LastStart:
    """Bring the lane's sandbox up with the version's files in it, run its start and watch it to its end."""
    began = datetime.now(UTC)
    try:
        session = await _lane_sandbox(app, hold, row)
        if row.held_version != app.number:
            await _fill(session, app, hold, row)
        await hold.write_version(app.number)
        await run_start(session, app.folder, app.start)
    except LaneHoldLostError:
        raise
    except Exception as exc:
        logger.warning("publications: the sandbox of %s could not be brought up", _named(app), exc_info=True)
        return LastStart(began, "sandbox_failed", error_text(exc), None)
    return await _watched(session, app)


def _named(app: LaneVersion) -> str:
    return f"the {app.lane} app of publication {app.record.name}, version {app.number}"


async def _lane_sandbox(app: LaneVersion, hold: LaneHold, row: AppRow) -> SandboxSession:
    """The lane's sandbox, up with the version's environment and the publication's profile, no start running in it."""
    sandbox = tai42_app.sandboxes.require_sandbox()
    while True:
        info = await settled_session(workspace_key(app.record.document_id, app.lane))
        if info is not None and info.state == "running":
            session = await sandbox.get_session(info.id)
            await end_start(session)
            if _is_the_lane_s(info, row, app):
                return session
            await sandbox.sleep_session(info.id)
        await sandbox.prepare_environment(app.environment)
        try:
            session = await sandbox.create_session(await app_session_spec(app.record, app.body, app.settings, app.lane))
        except SandboxWorkspaceHeldError:
            # Another caller took the key since the read.
            continue
        await hold.write_sandbox(session.id, app.settings.sandbox_profile)
        return session


def _is_the_lane_s(info: SandboxSessionInfo, row: AppRow, app: LaneVersion) -> bool:
    """Whether a sandbox that is up is the one the row names, up with what ``app`` asks for."""
    return info.id == row.session and info.cache_key == app.environment.cache_key and _holds_profile(row, app)


async def _fill(session: SandboxSession, app: LaneVersion, hold: LaneHold, row: AppRow) -> None:
    """Put the version's files in its folder, those of the version ``row`` holds removed."""
    archive = await require_storage_provider().load_bytes(app.archive)
    held_path = None
    if row.held_version is not None:
        held = await publication_store().version(app.record.name, row.held_version)
        held_path = _folder_of(read_body(held.body))
    # A fill cut short leaves no version's files whole, so the lane holds none until this one's stand.
    await hold.clear_version()
    await fill_folder(session, app.folder, archive, held_path=held_path)


async def _watched(session: SandboxSession, app: LaneVersion) -> LastStart:
    """Watch the start that was just run until it answers or fails."""
    began = datetime.now(UTC)
    try:
        error = await _failure_to_answer(session, app)
        output = await read_start_output(session)
    except Exception as exc:
        logger.warning("publications: %s could not be watched as it started", _named(app), exc_info=True)
        return LastStart(began, "start_failed", error_text(exc), None)
    if error is not None:
        logger.warning("publications: %s did not start: %s", _named(app), error)
        return LastStart(began, "start_failed", error, output)
    logger.info("publications: %s started", _named(app))
    return LastStart(began, "ok", None, output)


async def _failure_to_answer(session: SandboxSession, app: LaneVersion) -> str | None:
    """Look at the start until its port answers, ``None``, or it has failed, the words for how."""
    timeout = publications_settings().start_timeout_seconds
    try:
        async with asyncio.timeout(timeout):
            while not await port_answers(session, app.port):
                if not await start_is_running(session):
                    return f"the start command ended without listening on port {app.port}"
                await asyncio.sleep(_LOOK_SECONDS)
    except TimeoutError:
        await end_start(session)
        return f"port {app.port} did not answer within {timeout} seconds"
    return None


def _folder_of(body: PublicationVersionBody) -> str:
    if body.source is None or body.source.kind != "session":
        raise ValueError("an app's version names no folder of a session's workspace")
    return body.source.path


__all__ = [
    "AppDidNotStartError",
    "AppUnavailableError",
    "AppUp",
    "LaneVersion",
    "app_up",
    "app_up_again",
    "lane_version",
]
