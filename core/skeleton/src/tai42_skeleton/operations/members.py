"""The directory of every person, fanning out over the accounts-provider registry.

``list_members`` aggregates every registered accounts provider's people and
outstanding invitations, and every ``human`` principal no provider owns, into one
deployment-wide view, so a generic Members screen can render without knowing how
each person is provisioned or which providers are installed. Each provider
supplies its own :class:`~tai42_contract.accounts.models.MemberListing` through
the contract seam; the aggregate wraps each entry into a wire row carrying the
owning provider's declared display name, the opaque routing tokens (handle +
applicable action keys) and, for a member, each principal's access-control
``disabled`` state and the role it holds, JOINED from the platform's own records.

The operation fans out over the CURRENT epoch's live accounts-provider instances —
the ones the epoch build eagerly instantiated and recorded — rather than
re-instantiating a provider per call, the same source
:mod:`~tai42_skeleton.operations.login` reads. Provider errors propagate (loud,
never a silently dropped provider's accounts). A principal id a provider names that the
platform does not hold is left out of its member's row and logged: the member stays listed,
with the actions that finish or repair it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from tai42_contract.accounts import (
    InviteRow,
    MemberDirectory,
    MemberEntry,
    MemberPrincipalState,
    MemberRow,
)
from tai42_contract.errors import UnavailableError

from tai42_skeleton.access_control import management, roles
from tai42_skeleton.operations._authority import require_admin, resolve_caller
from tai42_skeleton.operations.accounts_members import member_claiming
from tai42_skeleton.operations.accounts_providers import active_accounts_providers
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import ForbiddenError
from tai42_skeleton.operations.member_actions import (
    _encode_action_key,
    _encode_handle,
)

logger = logging.getLogger(__name__)


def _joined_principals(
    principal_rows: Mapping[str, Mapping[str, Any]],
    role_by_principal: Mapping[str, str | None],
    provider_name: str,
    entry: MemberEntry,
) -> list[MemberPrincipalState]:
    """The joined state of each principal of ``entry`` the platform holds.

    A provider's record and the principal are written one after the other, so the record can
    stand alone: during a removal, after one that failed midway, after a restore of the record
    only. An id the platform does not hold has no state to join: it is left out and logged, and
    the row stands without it.
    """
    states: list[MemberPrincipalState] = []
    for principal_id in entry.principal_ids:
        if principal_id in principal_rows and principal_id in role_by_principal:
            states.append(_principal_state(principal_rows[principal_id], role_by_principal[principal_id]))
        else:
            logger.warning(
                "members: accounts provider %r names principal %r for member %r, and the platform holds no such "
                "principal; the member is listed without it",
                provider_name,
                principal_id,
                entry.id,
            )
    return states


def _principal_state(row: Mapping[str, Any], role: str | None) -> MemberPrincipalState:
    """A principal record's joined state, with the role it holds."""
    return MemberPrincipalState(
        user_id=row["user_id"], display_name=row["display_name"], disabled=row["disabled"], role=role
    )


def _row_role(principals: list[MemberPrincipalState]) -> str | None:
    """The one role every principal holds, or ``None`` when there is no single name."""
    held = {state.role for state in principals}
    return held.pop() if len(held) == 1 else None


def _platform_person_row(row: Mapping[str, Any], role: str | None) -> MemberRow:
    """The row of a ``human`` principal no provider owns: its own person, held by the platform."""
    return MemberRow(
        id=row["user_id"],
        email=None,
        role=role,
        created_at=row["created_at"],
        principals=[_principal_state(row, role)],
        disabled=row["disabled"],
        handle=None,
        provider_name=None,
        action_keys=[],
    )


@operation(
    summary="List members and invites",
    tags=["access-control"],
    errors=[ForbiddenError, UnavailableError],
    response_model=MemberDirectory,
)
async def list_members() -> MemberDirectory:
    """List every person and every provider's invitations (admin only).

    Each provider's :meth:`~tai42_contract.accounts.provider.AccountsProvider.list_members`
    supplies its own members and invites; the aggregate wraps them into wire rows in provider
    name order, minting each row's opaque handle and action keys and joining each member
    principal's display name and ``disabled`` state (the principal store, read once per call)
    and the role it holds. The provider's declared
    :meth:`~tai42_contract.accounts.provider.AccountsProvider.display_name` rides on every
    member and invite row it owns. After the providers' rows comes one row per ``human``
    principal no provider's listing names and no provider answers is its own, in display-name
    order — its own person, held by the platform. A person invited whose principal exists is the
    inviting provider's: their one row is the invite's until they accept. A service principal and
    the deployment's own are no person's and have no row.
    The roles of every row's principals are one ``principal_roles`` read; such a ``human``
    principal removed between the two reads is gone and has no row. A row's ``disabled``
    is derived True only when EVERY principal is disabled; its ``role`` is the one role every
    principal holds, else ``None``. A member none of whose principals the platform holds has a
    row all the same: ``principals`` empty, ``disabled`` True, ``role`` ``None``. Provider errors
    propagate (loud, never a silently empty listing).
    """
    caller = await resolve_caller()
    require_admin(caller)
    principal_rows = {row["user_id"]: row for row in await management.list_principals()}
    listings = [
        (name, provider.display_name(), await provider.list_members()) for name, provider in active_accounts_providers()
    ]
    listed_ids = [
        principal_id for _, _, listing in listings for entry in listing.members for principal_id in entry.principal_ids
    ]
    listed = set(listed_ids)
    unlisted = [row for row in principal_rows.values() if row["kind"] == "human" and row["user_id"] not in listed]
    platform_persons = sorted(
        [row for row in unlisted if await member_claiming(row["user_id"]) is None],
        key=lambda row: (row["display_name"], row["user_id"]),
    )
    role_by_principal = await roles.principal_roles([*listed_ids, *(row["user_id"] for row in platform_persons)])
    members: list[MemberRow] = []
    invites: list[InviteRow] = []
    for name, provider_name, listing in listings:
        for entry in listing.members:
            principals = _joined_principals(principal_rows, role_by_principal, name, entry)
            members.append(
                MemberRow(
                    id=entry.id,
                    email=entry.email,
                    role=_row_role(principals),
                    created_at=entry.created_at,
                    principals=principals,
                    disabled=all(state.disabled for state in principals),
                    handle=_encode_handle(name, entry.id),
                    provider_name=provider_name,
                    action_keys=[_encode_action_key(name, action_id) for action_id in entry.actions],
                )
            )
        invites.extend(
            InviteRow(
                id=entry.id,
                email=entry.email,
                role=entry.role,
                created_at=entry.created_at,
                expires_at=entry.expires_at,
                handle=_encode_handle(name, entry.id),
                provider_name=provider_name,
                action_keys=[_encode_action_key(name, action_id) for action_id in entry.actions],
            )
            for entry in listing.invites
        )
    members.extend(
        _platform_person_row(row, role) for row, role in roles.rows_with_roles(platform_persons, role_by_principal)
    )
    return MemberDirectory(members=members, invites=invites)
