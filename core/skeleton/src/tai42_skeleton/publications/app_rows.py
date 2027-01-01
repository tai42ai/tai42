"""What the platform keeps of a published app: one row of ``publication_apps`` per sandbox of the app, its lane.

A lane's row is made by its first hold and goes with the publication's document. The hold,
``starting_since``, is what one worker brings the lane up under: every other write of the row is
its holder's, refused once another worker has taken the hold.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal, LiteralString

from psycopg import sql
from psycopg.errors import ForeignKeyViolation
from tai42_contract.errors import UnavailableError
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.publications import PUBLICATION_KIND
from tai42_kit.clients.impl.postgres import read_connection
from tai42_kit.template.concurrent_faults import faults_as_themselves

from tai42_skeleton.db.owned_rows import owned_rows_pool, require_owned_rows
from tai42_skeleton.publications.settings import publications_settings
from tai42_skeleton.versioning.transaction import write_cursor

_STORE: Final = "store of published apps"

#: A sandbox of an app: the one its live version runs in, or the one its test version does.
Lane = Literal["live", "test"]

#: How a start ended: the app answered, it did not, or its sandbox could not be prepared, created, woken or filled.
StartOutcome = Literal["ok", "start_failed", "sandbox_failed"]


@dataclass(frozen=True)
class AppRow:
    """A lane's row.

    ``session`` is the lane's sandbox session once made, ``held_version`` the version whose files stand in it whole,
    ``None`` where none does, and ``held_profile`` the sandbox profile, ``None`` the deployment's default.
    ``starting`` is whether a worker holds the lane now. The rest is the last start's, all ``None`` before the first.
    """

    session: str | None = None
    held_version: int | None = None
    held_profile: str | None = None
    starting: bool = False
    started_at: datetime | None = None
    start_outcome: StartOutcome | None = None
    start_error: str | None = None
    start_output: str | None = None


@dataclass(frozen=True)
class LastStart:
    """The end of a start: ``error`` is ``None`` exactly where ``outcome`` is ``ok``, ``output`` its log's tail.

    With ``sandbox_failed`` no command ran: ``started_at`` is the attempt's time and ``output`` is ``None``.
    """

    started_at: datetime
    outcome: StartOutcome
    error: str | None
    output: str | None


class LaneHoldLostError(UnavailableError):
    """A write under a lane's hold that another worker has taken, or whose publication is gone."""

    def __init__(self, document_id: int, lane: Lane) -> None:
        """Name the lane of the publication ``document_id``."""
        super().__init__(f"the start of publication {document_id}'s {lane} app was taken over")


# A hold stands until it is older than the start timeout.
_HELD: Final = sql.SQL("coalesce(publication_apps.starting_since >= now() - make_interval(secs => %s), FALSE)")

# In the order of the fields of :class:`AppRow`.
_COLUMNS: Final = sql.SQL(
    "session, held_version, held_profile, {held} AS starting, started_at, start_outcome, start_error, start_output"
).format(held=_HELD)

_SELECT_ROW: Final = sql.SQL("SELECT {columns} FROM publication_apps WHERE document_id = %s AND lane = %s").format(
    columns=_COLUMNS
)

_TAKE_HOLD: Final = sql.SQL(
    "INSERT INTO publication_apps (document_id, lane, starting_since) VALUES (%s, %s, now()) "
    "ON CONFLICT (document_id, lane) DO UPDATE SET starting_since = now() WHERE NOT {held} "
    "RETURNING starting_since"
).format(held=_HELD)


def _pool() -> AbstractAsyncContextManager[Any]:
    return owned_rows_pool(_STORE)


class LaneHold:
    """One worker's hold of a lane, and the writes of the lane's row made under it.

    A renewal may run beside another write of the same hold.
    """

    def __init__(self, document_id: int, lane: Lane, since: datetime) -> None:
        """Hold the lane whose row says ``since``."""
        self._document_id = document_id
        self._lane: Lane = lane
        self._since = since
        # A renewal moves the moment every write names the hold by.
        self._writing = asyncio.Lock()

    @asynccontextmanager
    async def kept(self) -> AsyncIterator[None]:
        """Renew the hold beside the work under it; a hold that is lost ends the work with its error."""
        with faults_as_themselves():
            async with asyncio.TaskGroup() as group:
                renewals = group.create_task(self._keep_renewing())
                yield
                renewals.cancel()

    async def _keep_renewing(self) -> None:
        while True:
            await asyncio.sleep(publications_settings().start_timeout_seconds / 3)
            await self.renew()

    async def renew(self) -> None:
        """Start the hold's time anew."""
        await self._write("starting_since = now()")

    async def write_sandbox(self, session: str, profile: str | None) -> None:
        """Write the sandbox session brought up and the sandbox profile it was brought up with."""
        await self._write("session = %s, held_profile = %s", session, profile)

    async def clear_version(self) -> None:
        """Write that no version's files stand whole in the sandbox: they are about to be replaced."""
        await self._write("held_version = NULL")

    async def write_version(self, version: int) -> None:
        """Write the version whose files stand whole in the sandbox."""
        await self._write("held_version = %s", version)

    async def release(self, start: LastStart) -> None:
        """End the hold with its start's outcome."""
        await self._write(
            "starting_since = NULL, started_at = %s, start_outcome = %s, start_error = %s, start_output = %s",
            start.started_at,
            start.outcome,
            start.error,
            start.output,
        )

    async def let_go(self) -> None:
        """End the hold with no start made under it: the last start stays as it was."""
        await self._write("starting_since = NULL")

    async def _write(self, assignments: LiteralString, *values: object) -> None:
        async with self._writing, write_cursor(None, _pool) as cur:
            await cur.execute(
                sql.SQL(
                    "UPDATE publication_apps SET {assignments} "
                    "WHERE document_id = %s AND lane = %s AND starting_since = %s RETURNING starting_since"
                ).format(assignments=sql.SQL(assignments)),
                (*values, self._document_id, self._lane, self._since),
            )
            row = await cur.fetchone()
            if row is None:
                raise LaneHoldLostError(self._document_id, self._lane)
            self._since = row[0]


class AppRows:
    """The rows of ``publication_apps``, by a publication's document id and a lane."""

    async def get(self, document_id: int, lane: Lane) -> AppRow | None:
        """The lane's row; ``None`` before the lane's first hold."""
        async with _pool() as pool, read_connection(pool) as conn, conn.cursor() as cur:
            await cur.execute(_SELECT_ROW, (publications_settings().start_timeout_seconds, document_id, lane))
            row = await cur.fetchone()
        return None if row is None else AppRow(*row)

    async def take_hold(self, document_id: int, lane: Lane) -> LaneHold | None:
        """Hold the lane, its row made where none stands; ``None`` while another worker holds it.

        A publication that is gone is out of reach.
        """
        try:
            async with write_cursor(None, _pool) as cur:
                await cur.execute(_TAKE_HOLD, (document_id, lane, publications_settings().start_timeout_seconds))
                row = await cur.fetchone()
        except ForeignKeyViolation as exc:
            raise RecordOutOfReachError(PUBLICATION_KIND, str(document_id)) from exc
        return None if row is None else LaneHold(document_id, lane, row[0])


_ROWS: Final = AppRows()


def app_rows() -> AppRows:
    """The apps' rows; a deployment with no skeleton database has none (a ``501``)."""
    require_owned_rows(_STORE)
    return _ROWS


__all__ = [
    "AppRow",
    "AppRows",
    "Lane",
    "LaneHold",
    "LaneHoldLostError",
    "LastStart",
    "StartOutcome",
    "app_rows",
]
