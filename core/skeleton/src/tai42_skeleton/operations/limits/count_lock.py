"""The lock a counted limit's seam holds around its count and its insert, one per person."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.db.lock_keys import PERSON_LIMIT_LOCK_NAMESPACE
from tai42_skeleton.db.locks import advisory_name_lock
from tai42_skeleton.operations.limits.person import Person


@asynccontextmanager
async def person_count_lock(person: Person) -> AsyncIterator[None]:
    """Hold ``person``'s lock for the body: two of their counted acts serialise, and the second counts the first's row.

    Keyed by the person's member id, or by the principal id of a principal no provider owns.
    """
    key = person.key if person.key is not None else person.principal_ids[0]
    async with advisory_name_lock(SKELETON_COMPONENT, PERSON_LIMIT_LOCK_NAMESPACE, key):
        yield


__all__ = ["person_count_lock"]
