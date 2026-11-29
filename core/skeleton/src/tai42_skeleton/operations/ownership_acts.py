"""The ownership acts every owned kind's doors share.

A create stamps the record's owner from the acting principal (a key's act: its principal) and
writes it under the owner-standing read; a write of an existing record — an edit, a new
version, a share, an unshare, a delete — is the owner's, asked of the one check first and
written under the same read. The share and the unshare set the record's ``visibility`` and
``shared_with`` and nothing else.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.ownership import (
    OwnedKind,
    OwnedRecord,
    OwnerEndedError,
    OwnershipAct,
    OwnerUnboundError,
    PrincipalId,
    RecordDisabledError,
    RecordOutOfReachError,
    sharing_act,
)

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.ownership import check_act, creating_owner, owned_write

#: Whom a record is shared with: named principals, or ``*``, the whole deployment.
ShareWith = Annotated[list[PrincipalId], Field(min_length=1)] | Literal["*"]

#: The refusals an owner's act on a named record may answer, for an operation's ``errors=``.
OWNER_ACT_ERRORS = (RecordOutOfReachError, OwnerEndedError, OwnerUnboundError)

#: The refusals a use of a named record may answer, for an operation's ``errors=``.
USE_ERRORS = (RecordOutOfReachError, RecordDisabledError)


class ShareRequest(BaseModel):
    """The share act's body: ``{"with": [<principal id>, ...] | "*"}``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    share_with: ShareWith = Field(
        alias="with",
        description="The principals the record is shared with, or '*' for the whole deployment.",
    )


class SharedRecordView(BaseModel):
    """A record's sharing after a share or an unshare."""

    name: str
    visibility: Literal["private", "shared"]
    shared_with: list[str] | Literal["*"] | None


# The ownership fields of a record its owner's edit carries over unchanged; ``runs_as`` and its
# fingerprint are the edit's own.
_KEPT_FIELDS = {"owner", "visibility", "shared_with", "enabled", "transferred_by", "transferred_at"}


def created_ownership(owner: str) -> dict[str, Any]:
    """The ownership fields a create writes for ``owner``: private, enabled, never transferred."""
    return {"owner": owner, "visibility": "private", "shared_with": None, "enabled": True}


def kept_ownership(record: OwnedRecord) -> dict[str, Any]:
    """The ownership fields of ``record`` an owner's edit carries over: all but ``runs_as`` and its fingerprint."""
    return record.model_dump(include=_KEPT_FIELDS)


@asynccontextmanager
async def owners_write(record: OwnedRecord, act: OwnershipAct, *, name: str, feature: str) -> AsyncIterator[None]:
    """Run the ``async with`` body — the owner's ``act`` on ``record``, named ``name`` under ``feature``.

    The one check is asked first, so a principal that is not the owner is refused before the
    body; the body makes the store write under the owner's standing read.
    """
    await check_act(record, act, name=name, feature=feature)
    async with owned_write(record.ownership_kind, record.owner):
        yield


async def write_ownership(existing: OwnedRecord | None, kind: OwnedKind, *, name: str, feature: str) -> dict[str, Any]:
    """The ownership fields a write naming ``name`` stores, its act asked of the one check.

    No ``existing`` record: a create, owned by :func:`~tai42_skeleton.ownership.creating_owner`
    (:class:`~tai42_contract.ownership.OwnerUnboundError` when no principal acts), the fields
    :func:`created_ownership` gives. An ``existing`` one: its owner's edit, its fields kept. The
    caller makes the store write under :func:`~tai42_skeleton.ownership.owned_write` of the
    fields' owner.
    """
    if existing is None:
        owner = creating_owner()
        if not owner:
            raise OwnerUnboundError(kind)
        return created_ownership(owner)
    await check_act(existing, OwnershipAct.EDIT, name=name, feature=feature)
    return kept_ownership(existing)


async def share_record[R: OwnedRecord](
    record: R,
    share_with: list[str] | Literal["*"] | None,
    *,
    name: str,
    feature: str,
    write: Callable[[R], Awaitable[None]],
) -> SharedRecordView:
    """Share ``record`` with ``share_with`` (``None``: unshare it), the owner's act, and store it through ``write``.

    A sharing the record's kind refuses (a personal kind's) is a ``400`` with the contract's text.
    """
    async with owners_write(record, sharing_act(share_with), name=name, feature=feature):
        try:
            updated = record.reshared(share_with)
        except ValueError as exc:
            raise BadRequestError(str(exc)) from exc
        await write(updated)
    return SharedRecordView(name=name, visibility=updated.visibility, shared_with=updated.shared_with)


__all__ = [
    "OWNER_ACT_ERRORS",
    "USE_ERRORS",
    "ShareRequest",
    "ShareWith",
    "SharedRecordView",
    "created_ownership",
    "kept_ownership",
    "owners_write",
    "share_record",
    "write_ownership",
]
