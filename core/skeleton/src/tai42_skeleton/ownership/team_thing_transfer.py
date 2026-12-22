"""The administrator's one-record transfer: the owner rewrite with its ``owner_transfers`` row, then the tell.

The record is read, its reach and its receiver decided, and the rewrite and the row landed under
the record's lock in one transaction under a share of the principal guard's lock
(:func:`~tai42_skeleton.ownership.record_lock.records_locked_under_share`), the receiver's and the
caller's standing and the three principals' names read in it — a former owner whose removal
deleted its row before the removal's pass reached the record named as its end's record names it;
the record leaves what an end of the former owner not done passes; the row is held by this worker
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
from tai42_contract.ownership import OwnerRewrite

from tai42_skeleton.operations.errors import standing_changed_refusal
from tai42_skeleton.ownership.end_rows import EndParty, ended_party_on, release_pass_claim_on
from tai42_skeleton.ownership.holds import new_holder_token
from tai42_skeleton.ownership.owed_completion import FormerOwnerNotToldError
from tai42_skeleton.ownership.record_lock import records_locked_under_share
from tai42_skeleton.ownership.standing import read_owners_standing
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


def _caller_row(principals: dict[str, dict[str, Any]], caller: str) -> dict[str, Any]:
    """The caller's row read under the share; a caller removed or disabled since its bind is refused."""
    row = principals.get(caller)
    if row is None or row["disabled"]:
        raise standing_changed_refusal()
    return row


async def _former_owner(conn: Any, principals: dict[str, dict[str, Any]], principal: str) -> EndParty:
    """The former owner as its row names it under the share, or, its row removed, as its newest end's record does.

    A former owner with neither breaks an invariant — the deployment's own has its row from boot and
    every other row is removed with an end recorded — and raises ``LookupError``.
    """
    row = principals.get(principal)
    if row is None:
        ended = await ended_party_on(conn, principal)
        if ended is None:
            raise LookupError(f"principal {principal} has no principal row to name it on the transfer's record")
        return ended
    return EndParty(principal=principal, name=row["display_name"], kind=cast("PrincipalKind", row["kind"]))


async def transfer_team_thing(caller: str, kind: str, name: str, to: str | None) -> TransferredThing:
    """Transfer another principal's private or disabled ``kind`` record ``name`` to ``to``, ``caller`` by default.

    Refused as the transfer's reach and receiver refuse it; a receiver that has ended, and a caller
    removed or disabled since its bind, are refused under the share, nothing written. Raises
    :class:`~tai42_skeleton.ownership.owed_completion.FormerOwnerNotToldError` where the
    record landed and its former owner's notification could not be written, or not recorded as told.
    """
    holder = new_holder_token()
    async with records_locked_under_share(kind, (name,)) as share:
        thing = await another_makers_team_thing(caller, kind, name)
        receiver = await transfer_receiver(thing, to if to is not None else caller)
        registration = thing.registration
        former_owner = thing.record.owner
        principals = await read_owners_standing(share, registration.kind, (receiver,), others=(former_owner, caller))
        receiving = principals[receiver]
        by = _caller_row(principals, caller)
        former = await _former_owner(share.connection, principals, former_owner)
        row = TransferRow(
            id=str(uuid.uuid4()),
            kind=kind,
            name=name,
            former_owner=former_owner,
            former_owner_name=former.name,
            former_owner_kind=former.kind,
            owner=receiver,
            owner_name=receiving["display_name"],
            transferred_by=caller,
            transferred_by_name=by["display_name"],
            transferred_at=datetime.now(UTC),
        )
        await insert_transfer_on(share.connection, row, holder)
        await release_pass_claim_on(share.connection, former_owner, kind, name)
        await registration.rewrite_owner(
            OwnerRewrite(name=name, owner=receiver, transferred_by=caller, transferred_at=row.transferred_at)
        )
    try:
        await tell_former_owner(row, registration.kind.noun.one)
        # Where the completer took the lapsed hold first, this write marks nothing; its tell carries the same id.
        await mark_transfer_told(row.id, holder)
    except Exception as exc:
        raise FormerOwnerNotToldError(registration.kind, name, receiver, exc) from exc
    return TransferredThing(
        name=name,
        kind=kind,
        owner=receiver,
        enabled=thing.record.enabled,
        transferred_by=caller,
        transferred_at=row.transferred_at,
    )


__all__ = ["TransferredThing", "transfer_team_thing"]
