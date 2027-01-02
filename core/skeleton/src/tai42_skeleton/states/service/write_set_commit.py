"""The commit of an ordered write set to the store, in one transaction.

A write set is a batch's items or what a unit staged; a unit's is written from its projected documents
where the store still stands as it was staged, and replayed through the apply path where it does not.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tai42_contract.states.models import ApplyResult, StateSubject
from tai42_kit.states.record_validation import validate_document
from tai42_kit.utils.data.jq_util import current_user_of_record

from tai42_skeleton.states.outbox.drain import drained
from tai42_skeleton.states.outbox.keys import record_key
from tai42_skeleton.states.outbox.models import OutboxPending
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.gate import GatedEntries
from tai42_skeleton.states.service.staging import (
    RecordName,
    StagedItemRecord,
    StagedReplace,
    record_name,
    subject_where,
)
from tai42_skeleton.states.store.writes import ProjectedWrite

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from psycopg import AsyncConnection
    from tai42_contract.ownership import PrincipalId
    from tai42_contract.states.models import CompletedOrigin, StateBatchWrite


def replace_result(result: ApplyResult, seq: float | None) -> ApplyResult:
    """``result`` with the committed ``seq``."""
    return result.model_copy(update={"seq": seq})


class _WriteSetCommitMixin(_StatesServiceBase):
    """The facet's one way to write a whole write set: all of it lands or none."""

    async def _commit_batch(self, writes: Sequence[StateBatchWrite]) -> list[ApplyResult]:
        """Apply an ordered batch as ONE transaction of its own, one :class:`ApplyResult` per item in input order.

        Items are STABLY sorted by ``(state, surviving subject)`` so two concurrent multi-subject commits take the
        record locks in one order rather than opposing; the items of one record keep their input order whichever
        of its names they use, so a record's writes land as authored. Each is written on the shared connection,
        so items on one subject read each other's uncommitted writes in order. Any item that raises propagates
        out of the transaction, rolling the WHOLE batch back — no partial write survives, loud. Each state is
        asked once of each distinct principal of its items.
        """
        keys = sorted({record_key(w.state, w.subject) for w in writes})
        asked = list(dict.fromkeys((w.state, w.principal) for w in writes))
        return await self._after_pending_saves(keys, lambda own: self._write_batch(own, writes), asked=asked)

    # jscpd:ignore-start — the signature the service's base declares for its other parts to call
    async def _after_pending_saves[T](
        self,
        keys: list[str],
        write: Callable[[AsyncConnection[Any]], Awaitable[T]],
        *,
        asked: Sequence[tuple[str, PrincipalId | None]],
    ) -> T:
        # jscpd:ignore-end — of the declared signature
        """What ``write`` gives in one transaction of its own, after the pending saves on the records ``keys``.

        ``write`` asks what it writes. Where a pending save holds it up, the use of each state of ``asked`` is asked
        of its principal, the acting one where ``None``, before the save is met.
        """

        async def own_transaction() -> T:
            async with self._store.begin() as own:
                # The write runs on this transaction's connection, so the pending-save check its own
                # reads would make runs here, before it.
                if not await self._store.outbox_check_records(own, keys):
                    return await write(own)
            for state, principal in asked:
                await self._used_scalars(state, [principal])
            raise OutboxPending(keys)

        return await drained(self, own_transaction)

    async def _write_batch(self, conn: AsyncConnection[Any], writes: Sequence[StateBatchWrite]) -> list[ApplyResult]:
        targets = await self._surviving_targets(conn, writes)
        entries = {w.principal: GatedEntries(self._catalog, w.principal) for w in writes}
        results: dict[int, ApplyResult] = {}
        for i in sorted(range(len(writes)), key=lambda i: targets[i]):
            item = writes[i]
            origin = self._complete_origin(item.origin)
            results[i] = await self._write_item(item, conn, origin=origin, entries=entries[item.principal])
        return [results[i] for i in range(len(writes))]

    async def _commit_writes(
        self,
        writes: Sequence[StateBatchWrite | StagedReplace],
        *,
        staged: Sequence[StagedItemRecord],
        conn: AsyncConnection[Any],
    ) -> list[ApplyResult]:
        """Apply what a unit staged — batch items and whole-document replaces — on the caller's transaction ``conn``.

        One :class:`ApplyResult` per item in input order, ordered and rolled back as :meth:`_commit_batch` is.
        ``staged`` holds one record per item: each record's validated projected document is written under a
        compare-and-set; a record whose base, declaration version or ledger moved, or whose names were merged since
        they were staged, replays its items through the store's apply path, validated once per staged batch.
        The set was admitted as it was staged, so nothing is asked.
        """
        results: dict[int, ApplyResult] = {}
        targets = await self._surviving_targets(conn, writes)
        order = sorted(range(len(writes)), key=lambda i: targets[i])
        groups: dict[RecordName, list[int]] = {}
        for i in order:
            groups.setdefault(targets[i], []).append(i)
        for indices in groups.values():
            first = writes[indices[0]]
            records = [staged[i] for i in indices]
            if any(r.canonical != records[0].canonical for r in records):
                # Projected apart, under names merged since: no one document holds them all.
                results.update(zip(indices, await self._replay_subject(conn, writes, staged, indices), strict=True))
                continue
            landed, seq = await self._store.write_projected(
                first.state,
                first.subject,
                version=records[0].version,
                base_seq=records[0].base_seq,
                document=records[-1].document,
                writes=[
                    ProjectedWrite(op_id=r.op_id, paths=r.paths, origin=r.completed_origin, ledger=r.ledger, row=r.row)
                    for r in records
                ],
                conn=conn,
            )
            if landed:
                for i in indices:
                    provisional = staged[i].provisional
                    results[i] = provisional if provisional.seq is None else replace_result(provisional, seq)
                continue
            replayed = await self._replay_subject(conn, writes, staged, indices)
            results.update(zip(indices, replayed, strict=True))
        return [results[i] for i in range(len(writes))]

    async def _surviving_targets(
        self, conn: AsyncConnection[Any], writes: Sequence[StateBatchWrite | StagedReplace]
    ) -> list[RecordName]:
        """The record each write lands on, named by its state and surviving subject; one name alone needs no read."""
        names = list(dict.fromkeys((w.state, w.subject) for w in writes))
        survivors = await self._store.surviving_subjects(names, conn=conn) if len(names) > 1 else {}
        return [record_name(w.state, survivors.get((w.state, w.subject), w.subject)) for w in writes]

    async def _write_item(
        self,
        item: StateBatchWrite | StagedReplace,
        conn: AsyncConnection[Any],
        *,
        origin: CompletedOrigin,
        validate: bool = True,
        admit_erasing: bool = False,
        entries: GatedEntries | None = None,
    ) -> ApplyResult:
        """Write one item on ``conn`` under its completed ``origin``, by the write its kind names."""
        if isinstance(item, StagedReplace):
            record = await self._replace_completed(
                item.state,
                item.subject,
                item.data,
                origin=origin,
                conn=conn,
                validate=validate,
                admit_erasing=admit_erasing,
                entries=entries,
            )
            return ApplyResult(applied=True, data=record.data, seq=record.seq, skipped=[])
        if item.ops is not None:
            return await self._apply_completed(
                item.state,
                item.subject,
                item.ops,
                op_id=item.op_id,
                origin=origin,
                conn=conn,
                validate=validate,
                admit_erasing=admit_erasing,
                entries=entries,
            )
        if item.template_jq is None:
            raise AssertionError
        outcome = await self._apply_template_jq_completed(
            item.state,
            item.subject,
            item.template_jq,
            item.input,
            op_id=item.op_id,
            origin=origin,
            conn=conn,
            validate=validate,
            admit_erasing=admit_erasing,
            entries=entries,
        )
        return ApplyResult(applied=outcome.applied, data=outcome.data, seq=outcome.seq, skipped=outcome.skipped)

    async def _replay_subject(
        self,
        conn: AsyncConnection[Any],
        writes: Sequence[StateBatchWrite | StagedReplace],
        staged: Sequence[StagedItemRecord],
        indices: list[int],
    ) -> list[ApplyResult]:
        """Replay one subject's staged items through the apply path, validating once per staged batch.

        A save is admitted when it is written, so its replay admits a person under its erase mark
        (``admit_erasing``): the erase's drain finishes it rather than meeting a refusal.

        Each item runs unvalidated under its stage-time completed origin, its program reading
        ``$current_user`` as at stage; after the last item of each
        batch the subject's document as it now stands is validated with the entry of the declaration
        version the replay holds locked, so the commit refuses only what one multi-op apply would.
        """
        last_of_batch = {staged[i].batch: i for i in indices}
        out: list[ApplyResult] = []
        for i in indices:
            item = writes[i]
            with current_user_of_record(staged[i].current_user):
                result = await self._write_item(
                    item, conn, origin=staged[i].completed_origin, validate=False, admit_erasing=True
                )
            out.append(result)
            if last_of_batch[staged[i].batch] == i:
                await self._validate_replayed(conn, item.state, item.subject, result)
        return out

    async def _validate_replayed(
        self, conn: AsyncConnection[Any], state: str, subject: StateSubject, result: ApplyResult
    ) -> None:
        document = result.data
        if document is None:
            view = await self._store.read_record_view(state, subject, conn=conn)
            if view["data"] is None:
                return
            document = view["data"]
        entry = await self._store.locked_entry(state, catalog=self._catalog, conn=conn)
        validate_document(entry.validator, document, where=subject_where(state, subject))
