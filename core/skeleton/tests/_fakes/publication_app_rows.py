"""In-memory rows of the published apps, set by the test or written under a lane's hold as the table's are."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

import pytest
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.publications import PUBLICATION_KIND

from tai42_skeleton.publications import app_rows as app_rows_module
from tai42_skeleton.publications.app_rows import AppRow, AppRows, Lane, LaneHold, LaneHoldLostError, LastStart
from tai42_skeleton.publications.settings import publications_settings


class MemoryAppRows(AppRows):
    """The rows by the publication's document id and the lane.

    ``holds`` is the moment each hold taken here was taken or last renewed; one older than the start timeout has
    lapsed. A row a test sets ``starting`` with no such moment is held for good. ``gone`` is the publications whose
    document is deleted.
    """

    def __init__(self) -> None:
        self.rows: dict[tuple[int, Lane], AppRow] = {}
        self.holds: dict[tuple[int, Lane], datetime] = {}
        self.gone: set[int] = set()

    def delete_publication(self, document_id: int) -> None:
        """Take the publication's rows and holds away with its document, as the table's cascade does."""
        self.gone.add(document_id)
        for lane in get_args(Lane):
            self.rows.pop((document_id, lane), None)
            self.holds.pop((document_id, lane), None)

    async def get(self, document_id: int, lane: Lane) -> AppRow | None:
        row = self.rows.get((document_id, lane))
        since = self.holds.get((document_id, lane))
        if row is None or since is None:
            return row
        timeout = timedelta(seconds=publications_settings().start_timeout_seconds)
        return replace(row, starting=since >= datetime.now(UTC) - timeout)

    async def take_hold(self, document_id: int, lane: Lane) -> LaneHold | None:
        if document_id in self.gone:
            raise RecordOutOfReachError(PUBLICATION_KIND, str(document_id))
        row = await self.get(document_id, lane) or AppRow()
        if row.starting:
            return None
        since = datetime.now(UTC)
        self.rows[document_id, lane] = replace(row, starting=True)
        self.holds[document_id, lane] = since
        return MemoryLaneHold(self, document_id, lane, since)


class MemoryLaneHold(LaneHold):
    """A hold of a lane of ``rows``."""

    def __init__(self, rows: MemoryAppRows, document_id: int, lane: Lane, since: datetime) -> None:
        super().__init__(document_id, lane, since)
        self._rows = rows

    async def renew(self) -> None:
        self._write_row()
        self._since = datetime.now(UTC)
        self._rows.holds[self._document_id, self._lane] = self._since

    async def write_sandbox(self, session: str, profile: str | None) -> None:
        self._write_row(session=session, held_profile=profile)

    async def clear_version(self) -> None:
        self._write_row(held_version=None)

    async def write_version(self, version: int) -> None:
        self._write_row(held_version=version)

    async def release(self, start: LastStart) -> None:
        self._write_row(
            starting=False,
            started_at=start.started_at,
            start_outcome=start.outcome,
            start_error=start.error,
            start_output=start.output,
        )
        del self._rows.holds[self._document_id, self._lane]

    async def let_go(self) -> None:
        self._write_row(starting=False)
        del self._rows.holds[self._document_id, self._lane]

    def _write_row(self, **values: Any) -> None:
        """Write ``values`` over the lane's row, refused where the row is gone or another hold stands on it."""
        key = (self._document_id, self._lane)
        row = self._rows.rows.get(key)
        if row is None or self._rows.holds.get(key) != self._since:
            raise LaneHoldLostError(*key)
        self._rows.rows[key] = replace(row, **values)


def install_app_rows(monkeypatch: pytest.MonkeyPatch, rows: MemoryAppRows) -> MemoryAppRows:
    """Make ``rows`` the published apps' rows, the skeleton database configured for them."""
    monkeypatch.setattr(app_rows_module, "_ROWS", rows)
    monkeypatch.setattr(app_rows_module, "require_owned_rows", lambda _store: None)
    return rows
