"""The administrator's existence view of the team things, and its transfer, disable and enable acts (admin only)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict
from tai42_contract.ownership import OwnerEndedError

from tai42_skeleton.operations._authority import require_admin, resolve_caller
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ForbiddenError,
    OperationFailedError,
    PermissionDeniedError,
)
from tai42_skeleton.ownership import acting_owner
from tai42_skeleton.ownership import team_things as _team_things
from tai42_skeleton.ownership.owed_completion import FormerOwnerNotToldError
from tai42_skeleton.ownership.team_thing_refusals import (
    AlreadyOwnedError,
    NotAPersonError,
    PrincipalMissingError,
    TeamThingOutOfReachError,
    UnregisteredTeamKindError,
)
from tai42_skeleton.ownership.team_thing_transfer import transfer_team_thing as _transfer_team_thing


class TeamThingsQuery(BaseModel):
    """The existence view's query: ``owner`` repeated, one ``kind``, and the previous page's ``next``."""

    model_config = ConfigDict(extra="forbid")

    owner: list[str] | None = None
    kind: str | None = None
    after_kind: str | None = None
    after_name: str | None = None


class TeamThingView(BaseModel):
    """What an administrator sees of a record: its name, its kind's key, its owner and ``enabled``."""

    name: str
    kind: str
    owner: str
    enabled: bool


class TransferredThingView(TeamThingView):
    """A record as the transfer left it: who transferred it, and when."""

    transferred_by: str
    transferred_at: datetime


class TransferBody(BaseModel):
    """The transfer's receiver: a person's principal, the caller's own when absent."""

    model_config = ConfigDict(extra="forbid")

    to: str | None = None


class TeamThingCursorView(BaseModel):
    """Where the next page begins: the last row's kind key and name."""

    kind: str
    name: str


class TeamThingPageView(BaseModel):
    """One page of the existence view."""

    items: list[TeamThingView]
    next: TeamThingCursorView | None


_REFUSALS = [ForbiddenError, PermissionDeniedError, OperationFailedError, UnregisteredTeamKindError]


async def _administrator() -> str:
    """The acting administrator's principal; a caller that is no administrator is refused."""
    require_admin(await resolve_caller())
    principal = acting_owner()
    if principal is None:
        raise OperationFailedError("no principal acts, so no administrator's view or act applies")
    return principal


def _view(row: _team_things.TeamThingRow) -> TeamThingView:
    return TeamThingView(name=row.name, kind=row.kind, owner=row.owner, enabled=row.enabled)


@operation(
    summary="List the team things an administrator may act on",
    tags=["ownership"],
    errors=[*_REFUSALS, BadRequestError, PrincipalMissingError],
    query_model=TeamThingsQuery,
    response_model=TeamThingPageView,
)
async def list_team_things(
    owner: list[str] | None = None,
    kind: str | None = None,
    after_kind: str | None = None,
    after_name: str | None = None,
) -> TeamThingPageView:
    """One page of every team thing the administrator may act on, in kind then name order.

    Another principal's records that are private or disabled, and the caller's own disabled ones;
    ``after_kind`` and ``after_name`` are the previous page's ``next`` and are given together.
    """
    caller = await _administrator()
    if (after_kind is None) != (after_name is None):
        raise BadRequestError("after_kind and after_name are given together")
    after = (
        _team_things.TeamThingCursor(kind=after_kind, name=after_name)
        if after_kind is not None and after_name is not None
        else None
    )
    page = await _team_things.list_team_things(caller, owners=owner, kind=kind, after=after)
    return TeamThingPageView(
        items=[_view(row) for row in page.items],
        next=TeamThingCursorView(kind=page.next.kind, name=page.next.name) if page.next is not None else None,
    )


@operation(
    summary="Transfer another maker's team thing",
    tags=["ownership"],
    errors=[
        *_REFUSALS,
        TeamThingOutOfReachError,
        PrincipalMissingError,
        NotAPersonError,
        AlreadyOwnedError,
        OwnerEndedError,
        FormerOwnerNotToldError,
    ],
    request_model=TransferBody,
    response_model=TransferredThingView,
)
async def transfer_team_thing(kind: str, name: str, to: str | None = None) -> TransferredThingView:
    """Transfer another principal's private or disabled record to ``to``, the caller when absent.

    The record's ``owner`` becomes the receiver, ``transferred_by`` the caller and
    ``transferred_at`` now, in one write with the transfer's record; then its former owner is told.
    """
    moved = await _transfer_team_thing(await _administrator(), kind, name, to)
    return TransferredThingView(
        name=moved.name,
        kind=moved.kind,
        owner=moved.owner,
        enabled=moved.enabled,
        transferred_by=moved.transferred_by,
        transferred_at=moved.transferred_at,
    )


@operation(
    summary="Disable another maker's team thing",
    tags=["ownership"],
    errors=[*_REFUSALS, TeamThingOutOfReachError],
    response_model=TeamThingView,
)
async def disable_team_thing(kind: str, name: str) -> TeamThingView:
    """Disable another principal's private or disabled record; one disabled already is answered unchanged."""
    return _view(await _team_things.disable_team_thing(await _administrator(), kind, name))


@operation(
    summary="Enable a disabled team thing",
    tags=["ownership"],
    errors=[*_REFUSALS, TeamThingOutOfReachError],
    response_model=TeamThingView,
)
async def enable_team_thing(kind: str, name: str) -> TeamThingView:
    """Enable a record the existence view lists; one enabled already is answered unchanged."""
    return _view(await _team_things.enable_team_thing(await _administrator(), kind, name))
