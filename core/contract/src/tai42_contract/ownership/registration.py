"""The registration an owned kind's store makes with the ownership registry.

The kind's level, key, feature and noun (:class:`~tai42_contract.ownership.kinds.OwnedKind`), then how its
records are listed, how a record's owner is rewritten, how its ``enabled`` is written and how its
records of given names are read; and, each where the kind has one, how its records are removed with
their owner's account, what it does when an account's end removed records, how the records shared
with a principal by name are listed and a record's sharing written, its share route and what its own
list shows of a record.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from tai42_contract.ownership.kinds import OwnedKind
from tai42_contract.ownership.record import PrincipalId

if TYPE_CHECKING:
    from tai42_contract.ownership.record import OwnedRecord


class OwnedRecordRow(BaseModel):
    """One record as a listing names it: the key its kind's routes address it by, its owner, its ``enabled``."""

    model_config = ConfigDict(frozen=True)

    name: str
    owner: PrincipalId
    enabled: bool


def existence_listed(caller: PrincipalId, record: OwnedRecord) -> bool:
    """Whether the existence view lists ``record`` to the administrator ``caller``.

    Another principal's record that is private or disabled, and the caller's own disabled one.
    """
    if record.owner == caller:
        return not record.enabled
    return record.visibility == "private" or not record.enabled


class ExistenceQuery(BaseModel):
    """One page of a kind's records an administrator may see exist.

    The records of ``owners`` (every owner when ``None``) that are private or disabled, in
    ``name`` order after ``after_name``, at most ``limit``; of ``caller``'s own, the disabled
    ones alone.
    """

    model_config = ConfigDict(frozen=True)

    caller: PrincipalId
    owners: tuple[PrincipalId, ...] | None
    after_name: str | None
    limit: Annotated[int, Field(ge=1)]

    def page(self, records: Iterable[tuple[str, OwnedRecord]]) -> list[OwnedRecordRow]:
        """This query's page cut from ``records`` — ``(name, record)`` pairs — for a store that reads them whole."""
        rows = [
            OwnedRecordRow(name=name, owner=record.owner, enabled=record.enabled)
            for name, record in records
            if (self.owners is None or record.owner in self.owners)
            and (self.after_name is None or name > self.after_name)
            and existence_listed(self.caller, record)
        ]
        return sorted(rows, key=lambda row: row.name)[: self.limit]


class OwnerRewrite(BaseModel):
    """The one write that moves a record to ``owner``, recording who moved it and when."""

    model_config = ConfigDict(frozen=True)

    name: str
    owner: PrincipalId
    transferred_by: PrincipalId
    transferred_at: datetime


class RemovedRecords(BaseModel):
    """The records of one kind an account's end removed: the kind and their names.

    ``served_names`` are the tool names that were served under them before the removal, empty for
    a kind that serves none.
    """

    model_config = ConfigDict(frozen=True)

    kind: OwnedKind
    names: tuple[str, ...]
    served_names: tuple[str, ...] = ()


#: Locks the named records of the kind told, on the transaction of the end that removed, till it ends.
LockRecords = Callable[[Collection[str]], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class OwnedKindRegistration:
    """What an owned kind's store hands the ownership registry.

    ``list_by_owner`` answers every record of one owner; ``list_for_existence`` one page of
    an :class:`ExistenceQuery`; ``records_named`` answers the records among the names asked, each
    with its name, a name no record holds absent — the reach of the records other kinds' answers
    name is read from it.

    ``rewrite_owner`` lands an :class:`OwnerRewrite` and ``write_enabled`` sets one record's
    ``enabled``. Each writer of one record, ``write_sharing`` among them, takes the record its caller
    read under the record's lock and writes from it; a record out of reach raises
    :class:`~tai42_contract.ownership.errors.RecordOutOfReachError`.

    The rest is ``None`` on a kind that has none:

    - ``remove_with_owner`` removes, of the names it is handed, each that is the owner's record as
      the kind's own delete removes it, finishes one an earlier run left part-removed, and answers
      the names that are gone after it ran; one standing as another's is left and not answered. A
      removal another worker carries out, as a session's holder does, counts as done once asked for.
      A personal kind's records go with their owner's account; a team kind's are removed only where
      the end deletes what the account owns.
    - ``told`` is the kind's own act on what an account's end removed, of any kind, awaited with
      one kind's :class:`RemovedRecords` after that kind's removal. It is handed the
      :data:`LockRecords` of its own records: it locks through it what it is to write, then reads
      it again and decides.
    - ``list_by_sharee`` answers the names of the records shared with one principal by name.
    - ``write_sharing`` shares one record with the principals named or ``*``, or makes it private for
      ``None``, and changes nothing else of it. A kind has both or neither: one never shared by
      name has neither.
    - ``share_route`` is the path template of the kind's share route as the route declares it
      (``/api/widgets/{name}/share``), its one parameter the record's name; the unshare route is
      the same path ending in ``/unshare``.
    - ``label`` answers what the kind's own list shows first of a record; a kind with none shows
      the record's name.
    """

    kind: OwnedKind
    list_by_owner: Callable[[str], Awaitable[Sequence[OwnedRecordRow]]]
    list_for_existence: Callable[[ExistenceQuery], Awaitable[Sequence[OwnedRecordRow]]]
    rewrite_owner: Callable[[OwnerRewrite, OwnedRecord], Awaitable[None]]
    write_enabled: Callable[[str, OwnedRecord, bool], Awaitable[None]]
    records_named: Callable[[Collection[str]], Awaitable[Sequence[tuple[str, OwnedRecord]]]]
    remove_with_owner: Callable[[str, Sequence[str]], Awaitable[Sequence[str]]] | None = None
    told: Callable[[RemovedRecords, LockRecords], Awaitable[None]] | None = None
    list_by_sharee: Callable[[str], Awaitable[Sequence[str]]] | None = None
    write_sharing: Callable[[str, OwnedRecord, list[str] | Literal["*"] | None], Awaitable[None]] | None = None
    share_route: str | None = None
    label: Callable[[OwnedRecord], str] | None = None


__all__ = [
    "ExistenceQuery",
    "LockRecords",
    "OwnedKindRegistration",
    "OwnedRecordRow",
    "OwnerRewrite",
    "RemovedRecords",
    "existence_listed",
]
