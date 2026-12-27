"""The registration an owned kind's store makes with the ownership registry.

Nine entries: the kind's level, key, feature and noun (:class:`~tai42_contract.ownership.kinds.OwnedKind`),
then how its records are listed, how a record's owner is rewritten, how its ``enabled`` is
written, how its records of given names are read, and — for a personal kind a plugin adds — how
its records go with their owner's account.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Annotated

from pydantic import BaseModel, ConfigDict, Field

from tai42_contract.ownership.kinds import OwnedKind, OwnershipLevel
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


@dataclass(frozen=True, slots=True)
class OwnedKindRegistration:
    """What an owned kind's store hands the ownership registry.

    ``list_by_owner`` answers every record of one owner; ``list_for_existence`` one page of
    an :class:`ExistenceQuery`; ``rewrite_owner`` lands an :class:`OwnerRewrite`;
    ``write_enabled`` sets one record's ``enabled``; ``records_named`` answers the records among
    the names asked, each with its name, a name no record holds absent — the reach of the records
    other kinds' answers name is read from it; ``remove_with_owner`` removes every record of one
    owner and answers their names — a personal kind's entry alone, so a team kind carrying one is
    refused.
    """

    kind: OwnedKind
    list_by_owner: Callable[[str], Awaitable[Sequence[OwnedRecordRow]]]
    list_for_existence: Callable[[ExistenceQuery], Awaitable[Sequence[OwnedRecordRow]]]
    rewrite_owner: Callable[[OwnerRewrite], Awaitable[None]]
    write_enabled: Callable[[str, bool], Awaitable[None]]
    records_named: Callable[[Collection[str]], Awaitable[Sequence[tuple[str, OwnedRecord]]]]
    remove_with_owner: Callable[[str], Awaitable[Sequence[str]]] | None = None

    def __post_init__(self) -> None:
        """Refuse a team kind that names a removal with its owner's account."""
        if self.remove_with_owner is not None and self.kind.level is OwnershipLevel.TEAM:
            raise ValueError(f"{self.kind.key}: a team kind passes with its owner's end and is never removed with it")


__all__ = ["ExistenceQuery", "OwnedKindRegistration", "OwnedRecordRow", "OwnerRewrite", "existence_listed"]
