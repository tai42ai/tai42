"""The pending-save shapes a state scan or a re-declare answers with.

A run's validated writes and deferred calls are saved durably before the reply and applied after
it, in per-subject order. A save that failed holds its subjects until an operator retries or
discards it, and one held for its reply's outcome holds them until the outcome releases it or an
operator discards it; the scans that keep serving over committed data name the held saves they
skipped.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from tai42_contract.states.models import StateDeclaration, StateSubject
from tai42_contract.states.validation import RecordCheckItem


class HeldPendingSave(BaseModel):
    """One outstanding save whose subjects are held, by a failed save or one awaiting a reply's outcome.

    A save is held when it has failed, when it awaits its reply's outcome past the deadline the scan
    waits, or when it is held behind an older save that did either. ``save_id`` names the held save,
    ``held_by`` the save holding it (equal to ``save_id`` for a save that holds its subjects itself),
    and ``subjects`` the subjects it writes. Frozen.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    save_id: str
    held_by: str
    subjects: list[StateSubject] = Field(default_factory=list[StateSubject])


class PruneResult(BaseModel):
    """The retention sweep's answer: the per-state record removal counts and the held saves it skipped."""

    model_config = ConfigDict(extra="forbid")

    pruned: dict[str, int] = Field(default_factory=dict[str, int])
    held: list[HeldPendingSave] = Field(default_factory=list[HeldPendingSave])


class StateDeclarationSaved(BaseModel):
    """A declare's answer: the stored ``declaration`` and the held saves it was accepted beside. Frozen."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    declaration: StateDeclaration
    held: list[HeldPendingSave] = Field(default_factory=list[HeldPendingSave])


class RecordCheckPage(BaseModel):
    """One keyset page of a state's records checked against its current effective schema.

    ``checked`` is how many records the page read; ``items`` are ONLY the records that do not fit
    (each a :class:`~tai42_contract.states.RecordCheckItem`), so a fully-fitting page has an empty
    ``items`` and a non-zero ``checked``. ``next_cursor`` is the cursor the next page reads from
    (``None`` on the last page), paging like ``list_subjects``/``search``; ``held`` names the held
    saves (:class:`HeldPendingSave`) whose subjects the page did not read over their uncommitted
    writes. Beside :class:`PruneResult` and :class:`StateDeclarationSaved`: a scan answer that
    names the held saves it skipped.
    """

    model_config = ConfigDict(extra="forbid")

    checked: int
    items: list[RecordCheckItem] = Field(default_factory=list[RecordCheckItem])
    next_cursor: str | None = None
    held: list[HeldPendingSave] = Field(default_factory=list[HeldPendingSave])
