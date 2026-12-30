"""The restored schedules' targets and stored inputs, checked as the create checks them, their media claimed by each.

A row at a session or an agent names a target its owner may fire at and a stored input the input act would take, its
media claimed for the schedule; a row the platform cannot read as a schedule record is the backend's to judge. The
media a stored schedule of a row's name holds that the row's input does not name are marked before the write. Once the
backend reports which rows it wrote, each written row's claims are settled and those media made due; a row it did not
write drops the claims it made and keeps the media its stored schedule names (every row, where the write raises), a
claim of a stored schedule of its name standing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError
from tai42_contract.backend import ScheduleImportReport, ScheduleRecord
from tai42_contract.errors import OperationError
from tai42_contract.sessions import SessionInput
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.interactions.record_media_claims import RecordClaims, settle_record_claims
from tai42_skeleton.operations.record_target import (
    checked_record_target,
    claim_record_input,
    drop_record_input,
    keep_media_let_go,
    mark_media_let_go,
    media_let_go,
    release_media_let_go,
)
from tai42_skeleton.operations.schedule_inputs import stored_schedule_input


@dataclass(frozen=True, slots=True)
class _HandedRow:
    """A row handed to the backend: its schedule's name, its claims and the media its write lets go."""

    name: str | None = None
    claims: RecordClaims = field(default_factory=RecordClaims)
    let_go: tuple[str, ...] = ()


class ScheduleInputRestore:
    """The rows a restore hands the backend, in order, each with its stored input's claims."""

    def __init__(self, stored: Sequence[ScheduleRecord]) -> None:
        """``stored``: the schedules stored before the restore, whose media a row written over one releases."""
        self._held = {record.name: _named_media(record.kwargs) for record in stored}
        self._handed: list[_HandedRow] = []

    async def admit(self, row: Any) -> str | None:
        """Why the create would refuse ``row``'s target or stored input; ``None`` admits it as the next row handed."""
        try:
            record = ScheduleRecord.model_validate(row)
        except ValidationError:
            self._handed.append(_HandedRow())
            return None
        if record.target_kind == "tool":
            await self._hand(record.name, SessionInput(), RecordClaims())
            return None
        try:
            stored_input = stored_schedule_input(record.kwargs) or SessionInput()
        except ValidationError as exc:
            return refusals_text(SessionInput, exc)
        owner = record.ownership.owner
        try:
            session_kind = await checked_record_target(record.target_kind, record.target_name, owner=owner)
            claims = await claim_record_input("schedule", record.name, session_kind, stored_input, owner=owner)
        except OperationError as exc:
            return str(exc)
        await self._hand(record.name, stored_input, claims)
        return None

    async def _hand(self, name: str, stored_input: SessionInput, claims: RecordClaims) -> None:
        """Take the row as handed, then mark what its write lets go: a mark that raises leaves the row to abandon."""
        let_go = media_let_go(self._held.get(name, []), stored_input.attachments)
        self._handed.append(_HandedRow(name=name, claims=claims, let_go=let_go))
        await mark_media_let_go("schedule", name, let_go)

    async def abandon(self) -> None:
        """No row was written: drop the claims every handed row made and keep the media its stored schedule names."""
        for row in self._handed:
            if row.name is not None:
                await self._unwritten(row.name, row)

    @staticmethod
    async def _unwritten(name: str, row: _HandedRow) -> None:
        await drop_record_input("schedule", name, row.claims)
        await keep_media_let_go("schedule", name, row.let_go)

    async def settle(self, report: ScheduleImportReport) -> None:
        """Settle each written row's claims and release what it let go; take back what the others claimed and marked."""
        unwritten = set(report.skipped_existing) | {error.index for error in report.errors}
        for index, row in enumerate(self._handed):
            if row.name is None:
                continue
            if index in unwritten:
                await self._unwritten(row.name, row)
            else:
                await settle_record_claims("schedule", row.name, row.claims)
                await release_media_let_go("schedule", row.name, row.let_go)


def _named_media(kwargs: dict[str, Any]) -> list[str]:
    stored_input = stored_schedule_input(kwargs)
    return [] if stored_input is None else list(stored_input.attachments)


__all__ = ["ScheduleInputRestore"]
