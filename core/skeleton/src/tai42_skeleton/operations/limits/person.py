"""The subject of the per-person settings: the person a principal belongs to, by the accounts providers' answer.

A principal an accounts provider owns belongs to the member that provider answers for it; a
``human`` principal no provider claims is a person of one, keyed by its own id; a service
principal and the deployment's own principal are no person's.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from tai42_contract.accounts import MemberEntry

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.operations.accounts_members import member_claiming, member_listed_as
from tai42_skeleton.operations.errors import NotFoundError

#: The sentence of every refusal that needs a person's settings where no principal acts.
NO_PRINCIPAL_ACTS: Final = "no principal acts, so no person's limits apply"


@dataclass(frozen=True)
class Person:
    """Whose settings a principal's acts read, and over which principals its counts run.

    ``key`` is the person's override key, or ``None`` for a principal that is no person's;
    ``principal_ids`` are the person's principals (the principal itself where it is no member's).
    """

    key: str | None
    principal_ids: tuple[str, ...]


@dataclass(frozen=True)
class KeyedPerson(Person):
    """A :class:`Person` that is somebody's: its override key is there."""

    key: str


class PersonNotFoundError(NotFoundError):
    """An id that is no member's and no person's principal."""

    def __init__(self, person: str) -> None:
        """Carry the one refusal text."""
        super().__init__(f"person {person} does not exist")


def _person_of_member(member: MemberEntry | None) -> KeyedPerson | None:
    """The person a member is, or ``None`` for no member."""
    return None if member is None else KeyedPerson(key=member.id, principal_ids=tuple(member.principal_ids))


async def _is_human_principal(principal_id: str) -> bool | None:
    """Whether ``principal_id`` is a ``human`` principal; ``None`` when no principal bears the id."""
    principal = await access_control_store().get_principal(principal_id)
    return None if principal is None else principal["kind"] == "human"


async def person_of_principal(principal_id: str) -> Person:
    """The person ``principal_id`` belongs to; an id no principal bears raises :class:`PersonNotFoundError`."""
    member = _person_of_member(await member_claiming(principal_id))
    if member is not None:
        return member
    unclaimed = Person(key=None, principal_ids=(principal_id,))
    if principal_id == DEPLOYMENT_PRINCIPAL:
        return unclaimed
    human = await _is_human_principal(principal_id)
    if human is None:
        raise PersonNotFoundError(principal_id)
    return KeyedPerson(key=principal_id, principal_ids=(principal_id,)) if human else unclaimed


async def person_named(person: str) -> KeyedPerson:
    """The person an administrator's ``<person>`` names: a member id, or any principal id of a person.

    A principal id resolves through :func:`person_of_principal`; any other id must be a member's.
    An id that names no person — a service principal's and the deployment's own among them —
    raises :class:`PersonNotFoundError`.
    """
    try:
        resolved = await person_of_principal(person)
    except PersonNotFoundError:
        member = _person_of_member(await member_listed_as(person))
        if member is None:
            raise
        return member
    if not isinstance(resolved, KeyedPerson):
        raise PersonNotFoundError(person)
    return resolved


__all__ = [
    "NO_PRINCIPAL_ACTS",
    "KeyedPerson",
    "Person",
    "PersonNotFoundError",
    "person_named",
    "person_of_principal",
]
