"""The subject of the per-person settings: the person a principal belongs to, by the accounts providers' answer.

A principal an accounts provider owns belongs to the member that provider answers for it; a
``human`` principal no provider claims is a person of one, keyed by its own id; a service
principal and the deployment's own principal are no person's.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

from tai42_contract.accounts import AccountsProvider, MemberEntry
from tai42_contract.errors import UnavailableError

from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.operations.accounts_providers import active_accounts_providers
from tai42_skeleton.operations.errors import NotFoundError


@dataclass(frozen=True)
class Person:
    """Whose settings a principal's acts read, and over which principals its counts run.

    ``key`` is the person's override key, or ``None`` for a principal that is no person's;
    ``principal_ids`` are the person's principals (the principal itself where it is no member's).
    """

    key: str | None
    principal_ids: tuple[str, ...]


class PersonNotFoundError(NotFoundError):
    """An id that is no member's and no person's principal."""

    def __init__(self, person: str) -> None:
        """Carry the one refusal text."""
        super().__init__(f"person {person} does not exist")


async def _one_member(
    answers_of: Callable[[AccountsProvider], Awaitable[Iterable[MemberEntry]]], refusal: str
) -> Person | None:
    """The member the active accounts providers' answers name, or ``None`` when none answers.

    Every active provider is asked once; two answering is refused with ``refusal`` and their
    names, never the first taken.
    """
    found = [(name, entry) for name, provider in active_accounts_providers() for entry in await answers_of(provider)]
    if len(found) > 1:
        names = ", ".join(name for name, _ in found)
        raise UnavailableError(f"{refusal}: {names}")
    if not found:
        return None
    entry = found[0][1]
    return Person(key=entry.id, principal_ids=tuple(entry.principal_ids))


async def _claiming_member(principal_id: str) -> Person | None:
    """The member the one accounts provider owning ``principal_id`` answers, or ``None`` when none owns it."""

    async def claim_of(provider: AccountsProvider) -> tuple[MemberEntry, ...]:
        member = await provider.member_of(principal_id)
        return () if member is None else (member,)

    return await _one_member(claim_of, f"principal {principal_id} is claimed by two accounts providers")


async def _is_human_principal(principal_id: str) -> bool | None:
    """Whether ``principal_id`` is a ``human`` principal; ``None`` when no principal bears the id."""
    principal = await access_control_store().get_principal(principal_id)
    return None if principal is None else principal["kind"] == "human"


async def person_of_principal(principal_id: str) -> Person:
    """The person ``principal_id`` belongs to; an id no principal bears raises :class:`PersonNotFoundError`."""
    member = await _claiming_member(principal_id)
    if member is not None:
        return member
    unclaimed = Person(key=None, principal_ids=(principal_id,))
    if principal_id == DEPLOYMENT_PRINCIPAL:
        return unclaimed
    human = await _is_human_principal(principal_id)
    if human is None:
        raise PersonNotFoundError(principal_id)
    return Person(key=principal_id, principal_ids=(principal_id,)) if human else unclaimed


async def _member_by_id(member_id: str) -> Person | None:
    """The member some active accounts provider lists under ``member_id``, or ``None``."""

    async def listed_as(provider: AccountsProvider) -> list[MemberEntry]:
        return [entry for entry in (await provider.list_members()).members if entry.id == member_id]

    return await _one_member(listed_as, f"member {member_id} is listed by two accounts providers")


async def person_named(person: str) -> Person:
    """The person an administrator's ``<person>`` names: a member id, or any principal id of a person.

    A principal id resolves through :func:`person_of_principal`; any other id must be a member's.
    An id that names no person — a service principal's and the deployment's own among them —
    raises :class:`PersonNotFoundError`.
    """
    try:
        resolved = await person_of_principal(person)
    except PersonNotFoundError:
        member = await _member_by_id(person)
        if member is None:
            raise
        return member
    if resolved.key is None:
        raise PersonNotFoundError(person)
    return resolved


__all__ = ["Person", "PersonNotFoundError", "person_named", "person_of_principal"]
