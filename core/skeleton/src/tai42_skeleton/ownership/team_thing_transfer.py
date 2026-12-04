"""The administrator's one-record transfer: the owner rewrite with its ``owner_transfers`` row, then the tell.

The rewrite and the row land in one transaction under a share of the principal guard's lock, the
receiver's standing and the three principals' names read in it; the row is held by this worker
from its write. After the commit the former owner is told and the row marked told in one write
fenced by the hold, which it releases. A tell that fails leaves the row owed to the ownership
completer, the transfer standing as written.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from tai42_contract.access_control.models import PrincipalKind
from tai42_contract.ownership import OwnerEndedError, OwnerRewrite

from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.ownership.holds import new_holder_token
from tai42_skeleton.ownership.team_thing_refusals import FormerOwnerNotToldError
from tai42_skeleton.ownership.team_things import another_makers_team_thing, transfer_receiver
from tai42_skeleton.ownership.tells import tell_former_owner
from tai42_skeleton.ownership.transfer_rows import TransferRow, insert_transfer_on, mark_transfer_told


@dataclass(frozen=True, slots=True)
class TransferredThing:
    """A record as the transfer left it."""

    name: str
    kind: str
    owner: str
    enabled: bool
    transferred_by: str
    transferred_at: datetime


def _standing_row(principals: dict[str, dict[str, Any]], principal: str) -> dict[str, Any]:
    """The row of ``principal`` read under the share; a principal with no row is an invariant breach, raised."""
    row = principals.get(principal)
    if row is None:
        raise LookupError(f"principal {principal} has no principal row to name it on the transfer's record")
    return row


async def transfer_team_thing(caller: str, kind: str, name: str, to: str | None) -> TransferredThing:
    """Transfer another principal's private or disabled ``kind`` record ``name`` to ``to``, ``caller`` by default.

    Refused as the transfer's reach and receiver refuse it; a receiver that has ended is refused
    under the share, nothing written. Raises
    :class:`~tai42_skeleton.ownership.team_thing_refusals.FormerOwnerNotToldError` where the
    record landed and its former owner's notification could not be written.
    """
    thing = await another_makers_team_thing(caller, kind, name)
    receiver = await transfer_receiver(thing, to if to is not None else caller)
    registration = thing.registration
    former_owner = thing.record.owner
    holder = new_holder_token()
    async with access_control_store().shared_guard_txn({former_owner, receiver, caller}) as share:
        receiving = share.principals.get(receiver)
        if receiving is None or receiving["disabled"]:
            raise OwnerEndedError(registration.kind, receiver)
        former = _standing_row(share.principals, former_owner)
        by = _standing_row(share.principals, caller)
        row = TransferRow(
            id=str(uuid.uuid4()),
            kind=kind,
            name=name,
            former_owner=former_owner,
            former_owner_name=former["display_name"],
            former_owner_kind=cast("PrincipalKind", former["kind"]),
            owner=receiver,
            owner_name=receiving["display_name"],
            transferred_by=caller,
            transferred_by_name=by["display_name"],
            transferred_at=datetime.now(UTC),
        )
        await insert_transfer_on(share.connection, row, holder)
        await registration.rewrite_owner(
            OwnerRewrite(name=name, owner=receiver, transferred_by=caller, transferred_at=row.transferred_at)
        )
    try:
        await tell_former_owner(row, registration.kind.noun.one)
    except Exception as exc:
        raise FormerOwnerNotToldError(registration.kind, name, receiver, exc) from exc
    # A hold lost to the completer before this write leaves the row its to mark: it tells under the same id.
    await mark_transfer_told(row.id, holder)
    return TransferredThing(
        name=name,
        kind=kind,
        owner=receiver,
        enabled=thing.record.enabled,
        transferred_by=caller,
        transferred_at=row.transferred_at,
    )


__all__ = ["TransferredThing", "transfer_team_thing"]
