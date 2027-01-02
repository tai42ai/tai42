"""The JSON shapes a ``state_outbox`` row carries, and the in-memory row the outbox works on.

A row stores a unit's staging serialized: every staged write with what it recorded at stage
(``OutboxItem``), every touched subject with the base it was staged against and its projected
document (``OutboxSubject``), and every deferred call (``OutboxCall``). A row awaiting a reply's
outcome carries its held writes as items with no stage record and no subjects: they are staged
nowhere and applied as written once the reply's status completes their input.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.states.models import (
    ApplyResult,
    CompletedOrigin,
    StateBatchWrite,
    StateSubject,
    WriteOrigin,
)

# A row held for its turn's reply: in flight, or parked while the turn waits on a later execution.
HeldStatus = Literal["awaiting_outcome", "parked"]
# Every status a ``state_outbox`` row takes; the one list the SQL predicates, the sweep's gauges, the
# operator door and its response models read.
RowStatus = Literal[HeldStatus, "pending", "calls", "running", "failed"]
ROW_STATUSES: tuple[RowStatus, ...] = get_args(RowStatus)
# What the operator door's listing keeps: every outstanding save, or the saves in one status an
# operator acts on.
PendingSavesFilter = Literal["outstanding", "failed", HeldStatus]
FailedPhase = Literal["records", "calls"]


class OutboxItem(BaseModel):
    """One staged write: a batch item (``write``) or a whole-document replace, with its stage record.

    ``ledger``, ``row`` and ``provisional`` are the stage record; a write held for a reply's outcome
    was never staged and carries none of them. ``current_user`` is what ``$current_user`` read where the
    write was made: its program reads the same whenever the save runs it.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["batch", "replace"]
    write: StateBatchWrite | None = None
    state: str | None = None
    subject: StateSubject | None = None
    data: dict[str, Any] | None = None
    origin: WriteOrigin | None = None
    completed_origin: CompletedOrigin
    current_user: str | None
    batch: int
    applied_ops: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])
    paths: list[list[Any]] = Field(default_factory=list[list[Any]])
    ledger: bool | None = None
    row: bool | None = None
    provisional: ApplyResult | None = None

    @property
    def written_state(self) -> str | None:
        """The state the item writes, whichever its kind."""
        return self.state if self.write is None else self.write.state


class OutboxSubject(BaseModel):
    """One staged subject: its canonical and aliases, the base it was staged against, its projection."""

    model_config = ConfigDict(extra="forbid")

    state: str
    subject: StateSubject
    canonical: StateSubject
    aliases: list[StateSubject] = Field(default_factory=list[StateSubject])
    base_seq: float | None
    declaration_version: int
    projected: dict[str, Any] | None


class OutboxCall(BaseModel):
    """One deferred call: its registered ``kind``, what it calls (``target``) and the kind's payload."""

    model_config = ConfigDict(extra="forbid")

    kind: str
    target: str
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class OutboxRow:
    """A ``state_outbox`` row as read."""

    id: int
    status: RowStatus
    record_keys: list[str]
    subject_keys: list[str]
    targets: list[str]
    states: list[str]
    run_id: str | None
    trace_id: str | None
    parent_span_id: str | None
    records: list[OutboxItem]
    subjects: list[OutboxSubject]
    calls: list[OutboxCall]
    calls_done: int
    attempts: int
    next_attempt_at: datetime | None
    claimed_by: str | None
    lease_until: datetime | None
    last_error: str | None
    failed_phase: FailedPhase | None
    created_at: datetime
    applicable_at: datetime | None
    records_applied_at: datetime | None
    failed_at: datetime | None
    turn_id: str | None
    landed_status: str | None

    def written_subjects(self) -> list[tuple[str, StateSubject]]:
        """Each ``(state, subject)`` the save writes, once: its staged subjects, else those of the writes it holds."""
        if self.subjects:
            return list(dict.fromkeys((staged.state, staged.canonical) for staged in self.subjects))
        return list(
            dict.fromkeys((item.write.state, item.write.subject) for item in self.records if item.write is not None)
        )


@dataclass(frozen=True, slots=True)
class RowApply:
    """What one apply of a row's record part came to.

    ``applied`` — this call applied it; ``not_pending`` — gone or past its record part already;
    ``awaiting`` — the row (``held_by``) awaiting its reply's outcome is this one or an older one
    sharing one of its record keys; ``held`` — an older failed row (``held_by``) shares one of its
    record keys; ``failed`` — the row is failed with its records unapplied, by this apply or by
    another runner's; ``retry`` — the row, or the older one it is ordered behind, is pending in its
    backoff, attempted now or not, and due in ``retry_in`` seconds; ``contended`` — a key lock was
    not granted in time. ``error`` is the failure this apply itself met, ``None`` when it met none
    and on a ``held`` answer, whose holder records its own.
    """

    outcome: Literal["applied", "not_pending", "awaiting", "held", "failed", "retry", "contended"]
    held_by: int | None = None
    error: BaseException | None = None
    retry_in: float | None = None


class OutboxPending(Exception):  # noqa: N818 - the service answers it by draining and calling again; no failure
    """A record read or write met a subject with an unapplied pending save.

    Raised by the store on a pooled read; the service drains ``keys`` and runs the call again.
    It never leaves the service.
    """

    def __init__(self, keys: list[str]) -> None:
        """Carry the record ``keys`` the store found pending."""
        super().__init__(f"pending state save on {keys}")
        self.keys = keys


@dataclass(frozen=True, slots=True)
class HeldRecord:
    """The document a held save was staged with, which a schema change is judged over."""

    save_id: str
    held_by: str
    subject: StateSubject
    document: dict[str, Any]
