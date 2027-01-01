"""A published app's two lanes: the state each is read in, and the sleep and the end of their sandboxes."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal, get_args

from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    SandboxError,
    SandboxSessionBeingCreatedError,
    SandboxSessionInfo,
    SandboxSessionNotRunningError,
    SandboxUnavailableError,
    SessionSandbox,
)
from tai42_kit.utils.error_text import failure_text

from tai42_skeleton.publications.app_rows import AppRow, Lane, app_rows
from tai42_skeleton.sessions.actor.compute import ComputeState, compute_state

logger = logging.getLogger(__name__)

LaneStateWord = Literal["nothing published", "starting", "up", "failed", "asleep"]

#: The file a start's output is appended to, below the sandbox's workspace.
START_LOG_PATH: Final = ".tai42/start.log"

START_OUTPUT_MAX_BYTES: Final = 64 * 1024

_START_OUTPUT_READ_SECONDS: Final = 10

# A log no start has made yet reads as empty.
_READ_START_OUTPUT: Final = (
    "sh",
    "-c",
    '[ ! -e "$1" ] || tail -c "$2" "$1"',
    "sh",
    START_LOG_PATH,
    str(START_OUTPUT_MAX_BYTES),
)


@dataclass(frozen=True)
class LaneState:
    """What a lane is and holds.

    ``version`` is the lane's version, ``held_version`` the one whose files stand whole in its sandbox and
    ``held_profile`` what the sandbox was last brought up with. ``started_at`` and ``start_error`` are the last
    start's, ``start_output`` the tail of its log.
    """

    state: LaneStateWord
    version: int | None
    held_version: int | None
    held_profile: str | None
    started_at: datetime | None
    start_error: str | None
    start_output: str | None


def workspace_key(document_id: int, lane: Lane) -> str:
    """The workspace key of a lane's sandbox, the same for as long as the publication stands."""
    key = f"publication-{document_id}"
    return key if lane == "live" else f"{key}-test"


async def lane_state_word(document_id: int, lane: Lane, *, version: int | None) -> LaneStateWord:
    """The state of a lane whose version is ``version``, ``None`` where it has none with files."""
    row = await app_rows().get(document_id, lane) or AppRow()
    return _state_word(row, await compute_state(row.session), version)


async def lane_state(document_id: int, lane: Lane, *, version: int | None) -> LaneState:
    """The state of a lane as :func:`lane_state_word` reads it, with what the lane holds and its last start.

    The start's output is read from the sandbox while it runs, else from the lane's row.
    """
    row = await app_rows().get(document_id, lane) or AppRow()
    compute = await compute_state(row.session)
    return LaneState(
        state=_state_word(row, compute, version),
        version=version,
        held_version=row.held_version,
        held_profile=row.held_profile,
        started_at=row.started_at,
        start_error=row.start_error,
        start_output=await _start_output(row, compute),
    )


def _state_word(row: AppRow, compute: ComputeState, version: int | None) -> LaneStateWord:
    if version is None:
        return "nothing published"
    if row.starting:
        return "starting"
    if row.start_outcome not in (None, "ok"):
        return "failed"
    if compute == "running" and row.start_outcome == "ok":
        return "up"
    return "asleep"


async def _start_output(row: AppRow, compute: ComputeState) -> str | None:
    if row.session is None or compute != "running":
        return row.start_output
    session = await tai42_app.sandboxes.require_sandbox().get_session(row.session)
    try:
        return await read_start_output(session)
    except SandboxSessionNotRunningError:
        # It went to sleep since its state was read.
        return row.start_output


async def read_start_output(session: SessionSandbox) -> str:
    """The tail of the start's log in the running ``session``, as a row stores it; empty before the first start."""
    read = await session.exec(_READ_START_OUTPUT, timeout_seconds=_START_OUTPUT_READ_SECONDS)
    if read.exit_code != 0:
        raise SandboxError(f"the start output could not be read: {read.stderr.strip()}")
    return failure_text(read.stdout)


async def sleep_app(document_id: int) -> None:
    """Sleep both sandboxes of an app, their disks kept; one being created or woken is left to its idle time."""
    for info in await _sandboxes_of(document_id):
        try:
            await tai42_app.sandboxes.require_sandbox().sleep_session(info.id)
        except SandboxSessionBeingCreatedError:
            logger.info("publications: sandbox %s is being brought up and is not slept", info.workspace_key)


async def destroy_app(document_id: int) -> None:
    """End both sandboxes of an app and remove their disks, while the app's rows still stand.

    One that cannot be ended raises, the one before it ended; run again, it ends what is left.
    """
    for info in await _sandboxes_of(document_id):
        await tai42_app.sandboxes.require_sandbox().destroy_session(info.id, remove_workspace=True)


async def _sandboxes_of(document_id: int) -> list[SandboxSessionInfo]:
    """The sandboxes of an app, found by their keys.

    A lane with no row never had one, and asks no provider. With no provider an app none of whose rows names a
    session has none.
    """
    lanes: tuple[Lane, ...] = get_args(Lane)
    read = {workspace_key(document_id, lane): await app_rows().get(document_id, lane) for lane in lanes}
    rows = {key: row for key, row in read.items() if row is not None}
    if not rows:
        return []
    try:
        sandbox = tai42_app.sandboxes.require_sandbox()
    except SandboxUnavailableError:
        if any(row.session is not None for row in rows.values()):
            raise
        return []
    return [info for info in await sandbox.list_sessions() if info.workspace_key in rows]


__all__ = [
    "START_LOG_PATH",
    "START_OUTPUT_MAX_BYTES",
    "LaneState",
    "LaneStateWord",
    "destroy_app",
    "lane_state",
    "lane_state_word",
    "read_start_output",
    "sleep_app",
    "workspace_key",
]
