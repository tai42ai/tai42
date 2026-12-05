"""The ownership acts every owned kind's doors share.

A create stamps the record's owner from the acting principal (a key's act: its principal) and
writes it under the owner-standing read; a write of an existing record — an edit, a new
version, a share, an unshare, a delete — is the owner's, read, asked of the one check and
written under the record's lock (:func:`~tai42_skeleton.ownership.owner_write.owners_write`).
The share and the unshare set the record's ``visibility`` and ``shared_with`` and nothing else.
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
    OwnerUnboundError,
    PrincipalId,
    RecordDisabledError,
    RecordOutOfReachError,
    sharing_act,
)

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.ownership import owners_upsert, owners_write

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
async def upserted_ownership(
    kind: OwnedKind, name: str, *, feature: str, read: Callable[[], Awaitable[OwnedRecord | None]]
) -> AsyncIterator[dict[str, Any]]:
    """Run the ``async with`` body — a write naming ``kind``'s record ``name`` — and yield the ownership it stores.

    No record ``read``: a create, the fields :func:`created_ownership` gives the owner the write
    decided. A record:
    its owner's edit, its fields kept. Read, decided and refused as
    :func:`~tai42_skeleton.ownership.owner_write.owners_upsert` does; the body makes the store
    write.
    """
    async with owners_upsert(kind, name, feature=feature, read=read) as decided:
        if decided.record is None:
            yield created_ownership(decided.owner)
        else:
            yield kept_ownership(decided.record)


async def share_record[R: OwnedRecord](
    kind: OwnedKind,
    name: str,
    share_with: list[str] | Literal["*"] | None,
    *,
    feature: str,
    read: Callable[[], Awaitable[R]],
    write: Callable[[R], Awaitable[None]],
) -> SharedRecordView:
    """Share ``kind``'s record ``name`` with ``share_with`` (``None``: unshare it), the owner's act.

    The record ``read`` answers is shared and stored through ``write`` under the record's lock. A
    sharing the record's kind refuses (a personal kind's) is a ``400`` with the contract's text.
    """
    async with owners_write(kind, name, sharing_act(share_with), feature=feature, read=read) as record:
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
    "share_record",
    "upserted_ownership",
]
