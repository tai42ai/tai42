"""``UpsertDecision`` — what a write naming an owned record decided under the record's lock."""

from __future__ import annotations

from dataclasses import dataclass

from tai42_contract.ownership.record import OwnedRecord, PrincipalId


@dataclass(frozen=True, slots=True)
class UpsertDecision[R: OwnedRecord]:
    """The owner a write naming a record stores, and the record it found.

    ``record`` is ``None`` for a create, whose ``owner`` is the acting principal's; otherwise the
    write is the record's owner's edit and ``owner`` is ``record.owner``.
    """

    owner: PrincipalId
    record: R | None


__all__ = ["UpsertDecision"]
