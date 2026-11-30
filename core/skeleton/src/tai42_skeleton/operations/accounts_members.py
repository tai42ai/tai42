"""The one member the active accounts providers answer: the member owning a principal, or the one listed under an id.

Every active provider is asked once; two answering is refused, never the first taken.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable

from tai42_contract.accounts import AccountsProvider, MemberEntry
from tai42_contract.errors import UnavailableError

from tai42_skeleton.operations.accounts_providers import active_accounts_providers


async def _one_member(
    answers_of: Callable[[AccountsProvider], Awaitable[Iterable[MemberEntry]]], refusal: str
) -> MemberEntry | None:
    """The member the active accounts providers' answers name, or ``None`` when none answers.

    Two answering raises :class:`UnavailableError` with ``refusal`` and their names.
    """
    found = [(name, entry) for name, provider in active_accounts_providers() for entry in await answers_of(provider)]
    if len(found) > 1:
        names = ", ".join(name for name, _ in found)
        raise UnavailableError(f"{refusal}: {names}")
    return found[0][1] if found else None


async def member_claiming(principal_id: str) -> MemberEntry | None:
    """The member the one accounts provider owning ``principal_id`` answers, or ``None`` when none owns it."""

    async def claim_of(provider: AccountsProvider) -> tuple[MemberEntry, ...]:
        member = await provider.member_of(principal_id)
        return () if member is None else (member,)

    return await _one_member(claim_of, f"principal {principal_id} is claimed by two accounts providers")


async def member_listed_as(member_id: str) -> MemberEntry | None:
    """The member some active accounts provider lists under ``member_id``, or ``None``."""

    async def listed_as(provider: AccountsProvider) -> list[MemberEntry]:
        return [entry for entry in (await provider.list_members()).members if entry.id == member_id]

    return await _one_member(listed_as, f"member {member_id} is listed by two accounts providers")


__all__ = ["member_claiming", "member_listed_as"]
