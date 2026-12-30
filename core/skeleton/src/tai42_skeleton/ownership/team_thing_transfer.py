"""The administrator's one-record transfer: its ``owner_transfers`` row, the owner rewrite, then the tell.

The record is read and its reach and receiver decided under the record's lock and a share of the
principal guard's lock (:func:`~tai42_skeleton.ownership.record_lock.records_locked_under_share`),
the receiver's and the caller's standing and the three principals' names read in it — a former owner
whose removal deleted its row before the removal's pass reached the record named as its end's record
names it. Under that lock the row is committed first, held by this worker, then the record's owner is
rewritten through its kind's own store, then the row is marked landed, each write of the row a
transaction of its own committed under the lock; so a record whose owner a transfer changed is always
on a row, whatever store keeps it. A rewrite that did not land takes its
row with it. A row a stopped worker left unmarked is marked landed from the record, which carries the
transfer's receiver and moment where its rewrite landed, by the next write of the record that shows
it — the owner's, the next administrator's act or end that moves or removes it — or by the ownership
completer, which deletes one the record does not show. The landed record leaves what an end of the
former owner not done passes.

Once landed, the former owner is told and the row marked told in one write fenced by the hold, which
it releases. Whatever fails after the rewrite landed leaves the row owed to the ownership completer,
the transfer standing as written, and is answered so.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from tai42_contract.access_control.models import PrincipalKind
from tai42_contract.ownership import OwnedKindRegistration, OwnedRecord, OwnerRewrite

from tai42_skeleton.app import instance
from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.errors import standing_changed_refusal
from tai42_skeleton.ownership.end_rows import EndParty, ended_party_on
from tai42_skeleton.ownership.holds import new_holder_token
from tai42_skeleton.ownership.owed_completion import FormerOwnerNotToldError
from tai42_skeleton.ownership.record_lock import records_locked_under_share
from tai42_skeleton.ownership.standing import read_owners_standing
from tai42_skeleton.ownership.team_things import another_makers_team_thing, transfer_receiver
from tai42_skeleton.ownership.tells import tell_former_owner
from tai42_skeleton.ownership.transfer_rows import (
    TransferRow,
    delete_transfer_on,
    insert_transfer,
    mark_transfer_told,
    read_transfer_on,
)
from tai42_skeleton.ownership.transfer_settle import mark_landed_on, settle_transfers_on, transfers_landed

logger = logging.getLogger(__name__)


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


async def _rewrite_owner(registration: OwnedKindRegistration, row: TransferRow, record: OwnedRecord) -> None:
    """Rewrite the owner of ``record`` as ``row`` records it; a rewrite that did not land deletes ``row`` and raises.

    A rewrite whose store failed after the write landed is one that landed.
    """
    try:
        await registration.rewrite_owner(
            OwnerRewrite(
                name=row.name,
                owner=row.owner,
                transferred_by=row.transferred_by,
                transferred_at=row.transferred_at,
            ),
            record,
        )
    except Exception:
        if transfers_landed(dict(await registration.records_named((row.name,))), (row,)):
            logger.warning("%s %s was transferred though its store failed", row.kind, row.name, exc_info=True)
            return
        async with skeleton_transaction() as conn:
            await delete_transfer_on(conn, row.id)
        raise


async def transfer_team_thing(caller: str, kind: str, name: str, to: str | None) -> TransferredThing:
    """Transfer another principal's private or disabled ``kind`` record ``name`` to ``to``, ``caller`` by default.

    Refused as the transfer's reach and receiver refuse it; a receiver that has ended, and a caller
    removed or disabled since its bind, are refused under the share, nothing written. A rewrite that
    did not land raises its store's own error, the record and its transfers as they were. Raises
    :class:`~tai42_skeleton.ownership.owed_completion.FormerOwnerNotToldError` for whatever failed once
    the record was the receiver's.
    """
    holder = new_holder_token()
    moved: tuple[OwnedKindRegistration, TransferRow, bool] | None = None
    try:
        async with records_locked_under_share(kind, (name,)) as share:
            thing = await another_makers_team_thing(caller, kind, name)
            receiver = await transfer_receiver(thing, to if to is not None else caller)
            registration = thing.registration
            former_owner = thing.record.owner
            principals = await read_owners_standing(
                share, registration.kind, (receiver,), others=(former_owner, caller)
            )
            by = _caller_row(principals, caller)
            former = await _former_owner(share.connection, principals, former_owner)
            await settle_transfers_on(share.connection, kind, (name,), {name: thing.record})
            row = TransferRow(
                id=str(uuid.uuid4()),
                kind=kind,
                name=name,
                former_owner=former_owner,
                former_owner_name=former.name,
                former_owner_kind=former.kind,
                owner=receiver,
                owner_name=principals[receiver]["display_name"],
                transferred_by=caller,
                transferred_by_name=by["display_name"],
                transferred_at=datetime.now(UTC),
                landed_at=None,
            )
            await insert_transfer(row, holder)
            await _rewrite_owner(registration, row, thing.record)
            moved = registration, row, thing.record.enabled
            async with skeleton_transaction() as conn:
                await mark_landed_on(conn, row)
        registration, row, enabled = moved
        await tell_former_owner(row, registration.kind.noun.one)
        # Where the completer took the lapsed hold first, this write marks nothing; its tell carries the same id.
        await mark_transfer_told(row.id, holder)
    except Exception as exc:
        if moved is None:
            raise
        registration, row, _enabled = moved
        raise FormerOwnerNotToldError(registration.kind, name, row.owner, exc) from exc
    return TransferredThing(
        name=name,
        kind=kind,
        owner=row.owner,
        enabled=enabled,
        transferred_by=caller,
        transferred_at=row.transferred_at,
    )


async def complete_transfer(row: TransferRow, holder: str) -> None:
    """Complete the transfer ``row`` held by ``holder``: marked landed where its record shows the rewrite, then told.

    One its record does not show, or whose record is gone, is deleted under the record's lock and
    nobody is told.
    """
    registration = instance.app.ownership.registration(row.kind)
    if row.landed_at is None:
        async with records_locked_under_share(row.kind, (row.name,)) as share:
            standing = dict(await registration.records_named((row.name,)))
            await settle_transfers_on(share.connection, row.kind, (row.name,), standing)
            settled = await read_transfer_on(share.connection, row.id)
            if settled is None:
                return
            if settled.landed_at is None:
                async with skeleton_transaction() as conn:
                    await delete_transfer_on(conn, settled.id)
                return
        row = settled
    await tell_former_owner(row, registration.kind.noun.one)
    await mark_transfer_told(row.id, holder)


__all__ = ["TransferredThing", "complete_transfer", "transfer_team_thing"]
