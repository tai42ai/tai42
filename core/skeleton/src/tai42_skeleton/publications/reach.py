"""A publication's reach through the one check: its record, and an act on it by the acting principal."""

from __future__ import annotations

from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError
from tai42_contract.publications import PUBLICATION_KIND
from tai42_contract.versioning.errors import DocumentNotFoundError

from tai42_skeleton.ownership.check import check_act
from tai42_skeleton.publications.store import PublicationRecord, publication_store


async def stored_publication(name: str) -> PublicationRecord:
    """The publication ``name``; a name no publication holds is out of reach."""
    try:
        return await publication_store().get(name)
    except DocumentNotFoundError as exc:
        raise RecordOutOfReachError(PUBLICATION_KIND, name) from exc


async def reached_publication(name: str, act: OwnershipAct) -> PublicationRecord:
    """The publication ``name`` once the one check lets the acting principal do ``act`` on it."""
    record = await stored_publication(name)
    await check_act(record.ownership, act, name=name)
    return record


__all__ = ["reached_publication", "stored_publication"]
