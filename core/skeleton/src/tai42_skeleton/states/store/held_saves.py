"""The saves with unapplied records on a state, read under its declaration's lock.

An act on a whole state drains its pending saves first; a save may be written between that drain and the act's
transaction. The act looks again here once it holds the declaration's lock, and refuses what it finds written since.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from tai42_contract.states.errors import DeclarationInUseError
from tai42_contract.states.pending import HeldPendingSave

from tai42_skeleton.states.outbox.models import HeldRecord, OutboxSubject
from tai42_skeleton.states.outbox.predicates import UNAPPLIED


@dataclass(frozen=True, slots=True)
class HeldUnderLock:
    """The saves with unapplied records on a state, read under its declaration's lock.

    ``saves`` are those the caller's drain counted and that are still outstanding, ``records`` the documents
    they write, and ``written_since`` the ids of every other one: saves written after that drain.
    """

    saves: list[HeldPendingSave]
    records: list[HeldRecord]
    written_since: list[int]


async def held_under_lock(cur: Any, name: str, held_saves: Sequence[HeldPendingSave]) -> HeldUnderLock:
    """State ``name``'s saves with unapplied records, on the transaction that locked its declaration.

    ``held_saves`` are those the caller's drain counted.
    """
    await cur.execute(
        f"SELECT id, subjects FROM state_outbox WHERE states @> ARRAY[%s]::text[] AND {UNAPPLIED} ORDER BY id",  # noqa: S608 constant status predicates, no input
        (name,),
    )
    known = {int(h.save_id): h for h in held_saves}
    held = HeldUnderLock(saves=[], records=[], written_since=[])
    for row in await cur.fetchall():
        save = known.get(int(row["id"]))
        if save is None:
            held.written_since.append(int(row["id"]))
            continue
        held.saves.append(save)
        for entry in row["subjects"]:
            staged = OutboxSubject.model_validate(entry)
            if staged.state == name and staged.projected is not None:
                held.records.append(
                    HeldRecord(
                        save_id=save.save_id,
                        held_by=save.held_by,
                        subject=staged.canonical,
                        document=staged.projected,
                    )
                )
    return held


def saves_written_since(state: str, held: HeldUnderLock, *, meanwhile: str, act: str) -> DeclarationInUseError:
    """The refusal of ``act`` for the saves written since its drain, while what ``meanwhile`` says went on."""
    return DeclarationInUseError(
        f"state {state!r} has pending save(s) {held.written_since} written while {meanwhile}; retry the {act}"
    )
