"""The restored schedules' targets and stored inputs, checked as the create checks them, their media claimed by each.

A row at a session or an agent names a target its owner may fire at and a stored input the input act would take, its
media claimed for the schedule; a row the platform cannot read as a schedule record is the backend's to judge. Once the
backend reports which rows it wrote, each written row's claims are settled and the media a stored schedule it was
written over held that its stored input no longer names are released; a row it did not write drops the claims it
made (every row, where the write raises), a claim of a stored schedule of its name standing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from tai42_contract.backend import ScheduleImportReport, ScheduleRecord
from tai42_contract.errors import OperationError
from tai42_contract.sessions import SessionInput

from tai42_skeleton.interactions.record_media_claims import RecordClaims
from tai42_skeleton.model_refusals import refusals_text
from tai42_skeleton.operations.record_target import (
    checked_record_target,
    claim_record_input,
    drop_record_input,
    settle_record_input,
)
from tai42_skeleton.operations.schedule_inputs import stored_schedule_input


@dataclass(frozen=True, slots=True)
class _HandedRow:
    """A row handed to the backend: its schedule's name, its stored input and its claims."""

    name: str | None
    stored_input: SessionInput
    claims: RecordClaims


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
            self._handed.append(_HandedRow(name=None, stored_input=SessionInput(), claims=RecordClaims()))
            return None
        if record.target_kind == "tool":
            self._handed.append(_HandedRow(name=record.name, stored_input=SessionInput(), claims=RecordClaims()))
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
        self._handed.append(_HandedRow(name=record.name, stored_input=stored_input, claims=claims))
        return None

    async def abandon(self) -> None:
        """No row was written: drop the claims every handed row made."""
        for row in self._handed:
            if row.name is not None:
                await drop_record_input("schedule", row.name, row.claims)

    async def settle(self, report: ScheduleImportReport) -> None:
        """Settle each written row's claims and release what it replaced; drop the claims the others made."""
        unwritten = set(report.skipped_existing) | {error.index for error in report.errors}
        for index, row in enumerate(self._handed):
            if row.name is None:
                continue
            if index in unwritten:
                await drop_record_input("schedule", row.name, row.claims)
            else:
                await settle_record_input(
                    "schedule", row.name, row.claims, self._held.get(row.name, []), row.stored_input.attachments
                )


def _named_media(kwargs: dict[str, Any]) -> list[str]:
    stored_input = stored_schedule_input(kwargs)
    return [] if stored_input is None else list(stored_input.attachments)


__all__ = ["ScheduleInputRestore"]
