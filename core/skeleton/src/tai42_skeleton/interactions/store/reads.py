"""The read/query/audit operations.

Every path that inspects the store without mutating the question lifecycle (the
pending audit, the rename referee's scans, the kill's target read, the parked-entry
listings). The reaper's due lists and claims live in ``reaper_dues``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from itertools import batched
from typing import TYPE_CHECKING, Any, cast

from redis.asyncio import Redis
from redis.exceptions import WatchError
from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.interactions import (
    DeliveryAddress,
    InteractionRequest,
    InteractionResponse,
    InteractionState,
    RunDoor,
)
from tai42_contract.states import StateContext, SubjectCandidates

from tai42_skeleton.utils.sorted_set_keyset import SortedSetPosition

from . import serde, ttl
from .keys import _StoreKeys
from .pending_order import PendingPosition, PendingQuestion
from .records import (
    KillDue,
    KillTarget,
    decode_kill_due,
    subjects_descriptor,
)

if TYPE_CHECKING:
    from .writes import PruneResult


def _raw_field(raw: dict[str | bytes, str | bytes], field: str) -> str | None:
    """Read one field from a raw hash mapping, tolerant of a decode / no-decode redis client."""
    for k, v in raw.items():
        if serde.as_str(k) == field:
            return serde.as_str(v)
    return None


# The read-only ``list_pending`` admin audit truncates each question to this many
# characters so one over-long question can never bloat the audit frame; the full
# text stays on the durable record (this preview is display-only).
_PENDING_QUESTION_PREVIEW_CHARS = 200

# The default cap on ``list_pending`` — the audit returns at most this many of the
# soonest-to-expire parks when a caller names no explicit limit.
_PENDING_LIST_DEFAULT_LIMIT = 500


class _StoreReads(_StoreKeys):
    if TYPE_CHECKING:
        # Provided by ``_StoreWrites`` in the composed ``InteractionStore``; ``pending``
        # reconciles an abandoned question through it.
        async def prune_pending(
            self, r: Redis, interaction_id: str, group_id: str, *, reason: str | None = None
        ) -> PruneResult: ...

    async def resolve_ticket(self, r: Redis, ticket: str) -> str | None:
        """Return the interaction id a callback ticket maps to, or ``None`` when it never existed or expired.

        Lookup-by-exact-key IS the comparison — no user-supplied string is
        compared in Python.
        """
        return serde.as_str(await cast("Awaitable[str | bytes | None]", r.get(self.ticket_key(ticket))))

    async def list_pending(
        self,
        r: Redis,
        *,
        now: datetime,
        readable: Callable[[InteractionRequest], bool],
        limit: int = _PENDING_LIST_DEFAULT_LIMIT,
    ) -> list[dict[str, Any]]:
        """A read-only admin audit of the currently-parked async asks.

        Every member of the per-interaction expiry index (``pending:expiry``),
        soonest deadline first, as a flat per-item mapping a scheduled watchdog tool can
        inspect natively.

        Reads the index by rank WITHOUT mutating it — no claim, no TTL change, no drop
        of a stale member (reconciling a vanished member stays the reaper's job) — so
        an audit never perturbs the park lifecycle. The lowest-scored (soonest to
        expire) ``limit`` members are returned; ``limit`` defaults to
        :data:`_PENDING_LIST_DEFAULT_LIMIT`. ``now`` is accepted for call-site symmetry
        with :meth:`due_expiries` (the audit lists ALL parks, due or not, so it does
        not filter on it). For each id the state hash is fetched; an id whose state has
        vanished (answered/expired/pruned between the index read and the hash read) is
        skipped, so a listed item always has live state, and a park ``readable`` refuses is skipped
        after the bounded scan.

        Per item: ``interaction_id``, ``group_id``, ``question`` (truncated to
        :data:`_PENDING_QUESTION_PREVIEW_CHARS`), ``channel``, ``recipient``,
        ``audience``, ``thread_id`` (the denormalized hash field when a park carries
        one — absent-tolerant, ``None`` for a park that carries none),
        ``expiry_at``, ``created_at``, ``mode``.
        """
        if limit <= 0:
            return []
        raw_ids = await r.zrange(self.pending_expiry_key, 0, limit - 1)
        items: list[dict[str, Any]] = []
        for raw_id in raw_ids:
            interaction_id = serde.as_str(raw_id)
            raw = await cast("Awaitable[dict[str | bytes, str | bytes]]", r.hgetall(self.state_key(interaction_id)))
            state = serde.state_from_raw(raw)
            if state is None or state.status != "pending":
                # Vanished, or an answered member lingering in the index before the
                # reaper reconciles it off: the index member is left untouched (that
                # stays the reaper's job) and the item is skipped, so a listed park is
                # always live and still awaiting an answer.
                continue
            if _raw_field(raw, "to") == "caller":
                # A caller ask never surfaces on a user-facing audit — it is addressed
                # to the parent run, answered only by resuming it.
                continue
            request = state.request
            if not readable(request):
                continue
            # ``thread_id`` is a denormalized hash field stamped only on an async park bound
            # to a conversation thread, so it is read from the raw hash (absent → ``None``)
            # rather than the parsed request (which never carries it). Normalize the key
            # across a decode/no-decode redis client.
            fields = {serde.as_str(k): serde.as_str(v) for k, v in raw.items()}
            question = request.question
            if len(question) > _PENDING_QUESTION_PREVIEW_CHARS:
                question = question[:_PENDING_QUESTION_PREVIEW_CHARS]
            items.append(
                {
                    "interaction_id": request.interaction_id,
                    "group_id": state.group_id,
                    "question": question,
                    "channel": request.channel,
                    "recipient": request.recipient,
                    "audience": request.audience,
                    "thread_id": fields.get("thread_id"),
                    "expiry_at": request.expiry_at.isoformat() if request.expiry_at is not None else None,
                    "created_at": request.created_at.isoformat(),
                    "mode": request.mode,
                }
            )
        return items

    async def parked_continuation_tools(self, r: Redis) -> list[str]:
        """Every currently-parked async interaction's ``continuation_tool``.

        Read by walking the FULL per-interaction expiry index (``pending:expiry``,
        member = interaction id) — one hash read per member, uncapped.

        Distinct from :meth:`list_pending` on purpose: that audit is bounded by
        ``limit`` (default :data:`_PENDING_LIST_DEFAULT_LIMIT`) and its item view omits
        ``continuation_tool`` entirely, so it cannot be the rename referee's source — a
        capped scan would silently miss a park and let a stranding rename through. The
        referee needs EVERY park's resume target, so this reads the whole index. A member
        whose state vanished/answered between the index read and the hash read (or a sync
        question wrongly indexed) carries no ``continuation_tool`` and is skipped.
        """
        tools: list[str] = []
        for raw_id in await r.zrange(self.pending_expiry_key, 0, -1):
            interaction_id = serde.as_str(raw_id)
            tool = serde.as_str(
                await cast(
                    "Awaitable[str | bytes | None]",
                    r.hget(self.state_key(interaction_id), "continuation_tool"),
                )
            )
            if tool is not None:
                tools.append(tool)
        return tools

    async def continuation_due_tools(self, r: Redis) -> list[str]:
        """Every answered/expired-but-not-yet-redelivered park's continuation ``tool``.

        Read by walking the FULL continuation-due index (``continuation:due``,
        member = interaction id) — one hash read per member, uncapped.

        The companion to :meth:`parked_continuation_tools` for the rename referee: an
        OPEN park lives in ``pending:expiry`` and resolves OUT of it on answer/expiry
        (``record_answer`` zrem), which durably enqueues the continuation-due record the
        reaper re-fires as ``run_tool(<tool>)``. That tool is a live holder THIS index —
        not the pending one — carries, so a rename between answer and redelivery would
        strand it unless both indices are unioned. A member whose record hash TTL-expired
        between the index read and the hash read is a genuinely-gone record and is
        skipped; a PRESENT record missing its ``tool`` field is torn and raises loudly,
        never a silent drop.
        """
        tools: list[str] = []
        for raw_id in await r.zrange(self.continuation_due_index_key, 0, -1):
            interaction_id = serde.as_str(raw_id)
            raw = await cast(
                "Awaitable[dict[str | bytes, str | bytes]]",
                r.hgetall(self.continuation_due_key(interaction_id)),
            )
            if not raw:
                continue
            fields = {serde.as_str(k): serde.as_str(v) for k, v in raw.items()}
            tool = fields.get("tool")
            if tool is None:
                raise RuntimeError(f"continuation-due record {interaction_id!r} present but carries no 'tool' field")
            tools.append(tool)
        return tools

    async def continuation_fingerprint(self, r: Redis, interaction_id: str) -> str | None:
        """The async fire's captured key fingerprint stashed on the state hash.

        ``""`` for a gate-off fire, or ``None`` when the question carries none (a
        sync question, or a state that has expired). The answer/expiry path passes
        it to the execution-identity bind that runs the stored continuation.
        """
        raw = await cast(
            "Awaitable[str | bytes | None]", r.hget(self.state_key(interaction_id), "continuation_fingerprint")
        )
        return serde.as_str(raw)

    async def continuation_due_present(self, r: Redis, interaction_id: str) -> bool:
        """Whether ``interaction_id``'s continuation-due record stands.

        The durable ticket a receiver-less resume delivers its terminal under; the kill seam clears
        it when the run is taken down.
        """
        return bool(await r.exists(self.continuation_due_key(interaction_id)))

    async def read_kill_due(self, r: Redis, interaction_id: str) -> KillDue | None:
        """``interaction_id``'s kill-due record, ``None`` where none stands."""
        raw = await cast("Awaitable[dict[str | bytes, str | bytes]]", r.hgetall(self.kill_due_key(interaction_id)))
        if not raw:
            return None
        return decode_kill_due(interaction_id, {serde.as_str(k): serde.as_str(v) for k, v in raw.items()})

    async def read_kill_target(self, r: Redis, interaction_id: str) -> KillTarget | None:
        """Read the run's delivery identity + subjects off whichever record survives, for a whole-run kill.

        Priority: the state hash (a pending park → ``"park"``, an answered/resuming entry →
        ``"running"``), then the waiting-outcome hash (``"outcome"``, a completed run's result),
        then the continuation-due record (``"running"``, an entry whose state hash aged out), then the
        door of the run that waits under this id (``"waiter"``, a chained call's key). Returns
        ``None`` when nothing live names this id. The ``delivery``/``run_delivery_id``/``subjects``
        are the run's, and ``chain_keys`` the chained calls the interaction is nested under,
        self-contained so the kill's durable record, the keys it fires and its terminal delivery
        survive the prune. ``continuation_tool`` is the continuation tool of the state hash's stored
        request (a hash without a request is a torn record and raises) or the continuation-due
        record's ``tool``.
        """
        raw_state = await cast("Awaitable[dict[str | bytes, str | bytes]]", r.hgetall(self.state_key(interaction_id)))
        if raw_state:
            fields = {serde.as_str(k): serde.as_str(v) for k, v in raw_state.items()}
            raw_delivery = fields.get("delivery")
            raw_subjects = fields.get("subjects")
            request = InteractionRequest.model_validate_json(fields["request"])
            raw_park_context = fields.get("continuation_state_context")
            return KillTarget(
                kind="park" if fields.get("status") == "pending" else "running",
                group_id=fields.get("group_id"),
                delivery=DeliveryAddress.model_validate_json(raw_delivery) if raw_delivery is not None else None,
                run_delivery_id=fields.get("run_delivery_id"),
                subjects=json.loads(raw_subjects) if raw_subjects is not None else None,
                continuation_tool=request.continuation_tool,
                identity=fields.get("continuation_identity"),
                fingerprint=fields.get("continuation_fingerprint"),
                state_context=(
                    StateContext.model_validate_json(raw_park_context) if raw_park_context is not None else None
                ),
            )
        raw_outcome = await cast(
            "Awaitable[dict[str | bytes, str | bytes]]", r.hgetall(self.outcome_key(interaction_id))
        )
        if raw_outcome:
            fields = {serde.as_str(k): serde.as_str(v) for k, v in raw_outcome.items()}
            raw_subjects = fields.get("subjects")
            return KillTarget(
                kind="outcome",
                group_id=None,
                delivery=None,
                run_delivery_id=None,
                subjects=json.loads(raw_subjects) if raw_subjects is not None else None,
            )
        raw_due = await cast(
            "Awaitable[dict[str | bytes, str | bytes]]", r.hgetall(self.continuation_due_key(interaction_id))
        )
        if raw_due:
            fields = {serde.as_str(k): serde.as_str(v) for k, v in raw_due.items()}
            raw_delivery = fields.get("delivery")
            raw_context = fields.get("state_context")
            due_context = StateContext.model_validate_json(raw_context) if raw_context is not None else None
            return KillTarget(
                kind="running",
                group_id=None,
                delivery=DeliveryAddress.model_validate_json(raw_delivery) if raw_delivery is not None else None,
                run_delivery_id=fields.get("run_delivery_id"),
                subjects=(
                    subjects_descriptor(due_subjects)
                    if due_context is not None and (due_subjects := due_context.addressed_subjects()) is not None
                    else None
                ),
                continuation_tool=fields.get("tool"),
                identity=fields.get("identity"),
                fingerprint=fields.get("fingerprint"),
                state_context=due_context,
            )
        raw_door = await cast("Awaitable[str | bytes | None]", r.hget(self.waiter_door_key(interaction_id), "door"))
        if raw_door is not None:
            door = RunDoor.model_validate_json(serde.as_str(raw_door))
            about = None if door.state_context is None else door.state_context.addressed_subjects()
            return KillTarget(
                kind="waiter",
                group_id=None,
                delivery=door.delivery,
                run_delivery_id=door.run_delivery_id,
                subjects=None if about is None else subjects_descriptor(about),
                identity=door.identity,
                fingerprint=door.fingerprint,
                state_context=door.state_context,
            )
        return None

    async def run_members(self, r: Redis, run_delivery_id: str) -> list[str]:
        """The park ids of the run ``run_delivery_id`` (``run_parks_key``), sorted.

        The kill reads it to revoke every park of the run; sorted so the walk order is deterministic.
        """
        raw = await cast("Awaitable[set[str | bytes]]", r.smembers(self.run_parks_key(run_delivery_id)))
        return sorted(serde.as_str(member) for member in raw)

    async def pending_run_members(self, r: Redis, run_delivery_id: str, *, excluding: str | None = None) -> list[str]:
        """The park ids of the run ``run_delivery_id`` still waiting on an answer, ``excluding`` left out, sorted."""
        members = sorted(
            serde.as_str(member)
            for member in await cast("Awaitable[set[str | bytes]]", r.smembers(self.run_parks_key(run_delivery_id)))
        )
        members = [member for member in members if member != excluding]
        if not members:
            return []
        pipe = r.pipeline()
        for member in members:
            pipe.hget(self.state_key(member), "status")
        statuses = await pipe.execute()
        return [member for member, status in zip(members, statuses, strict=True) if serde.as_str(status) == "pending"]

    async def open_run_members(self, r: Redis, run_delivery_id: str) -> list[str]:
        """The park ids of the run ``run_delivery_id`` the machinery still holds, sorted.

        A member is open while its question is pending or its continuation-due or kill-due record
        stands.
        """
        members = sorted(
            serde.as_str(member)
            for member in await cast("Awaitable[set[str | bytes]]", r.smembers(self.run_parks_key(run_delivery_id)))
        )
        if not members:
            return []
        pipe = r.pipeline()
        for member in members:
            pipe.hget(self.state_key(member), "status")
            pipe.exists(self.continuation_due_key(member))
            pipe.exists(self.kill_due_key(member))
        reads = await pipe.execute()
        return [
            member
            for member, (status, due, kill) in zip(members, batched(reads, 3, strict=True), strict=True)
            if serde.as_str(status) == "pending" or due or kill
        ]

    async def run_killed(self, r: Redis, run_delivery_id: str) -> bool:
        """Whether the run ``run_delivery_id`` was taken down (its ``run_killed_key`` mark stands)."""
        return bool(await r.exists(self.run_killed_key(run_delivery_id)))

    async def subject_members(self, r: Redis, kind: str, key: str) -> list[str]:
        """Every entry id addressed to ``(kind, key)`` across EVERY scope, de-duplicated.

        Walks the ``(kind, key)`` scopes index to each per-scope subject-parks set and unions their
        members WITHOUT a SCAN — the id list a subject erasure kills each of, reaching parks,
        running entries and waiting outcomes on any scope the subject ever parked under. A coarse
        scopes index may name a scope whose set is already drained, which simply contributes no
        members.
        """
        scope_tokens = [
            serde.as_str(token)
            for token in await cast("Awaitable[set[str | bytes]]", r.smembers(self.subject_scopes_key(kind, key)))
        ]
        seen: set[str] = set()
        members: list[str] = []
        for token in scope_tokens:
            scope_kind, _, scope_name = token.partition(":")
            parks_key = self.subject_parks_key(cast("ConversationTargetKind", scope_kind), scope_name, kind, key)
            for raw_member in await cast("Awaitable[set[str | bytes]]", r.smembers(parks_key)):
                member = serde.as_str(raw_member)
                if member not in seen:
                    seen.add(member)
                    members.append(member)
        return members

    async def count_open(self, r: Redis) -> int:
        """The live open-question count.

        Purge open-index members whose deadline has passed, then ``ZCARD``. All
        ``open_key`` access stays inside the store so no caller touches the key
        inline. The ``max_concurrent`` cap enforces itself atomically in
        ``reserve_open_slot``; this read serves callers that only need the current
        count.
        """
        await r.zremrangebyscore(self.open_key, 0, ttl.now_ms())
        return await cast("Awaitable[int]", r.zcard(self.open_key))

    async def question_pending(self, r: Redis, interaction_id: str) -> bool:
        """Whether ``interaction_id`` is still pending: one read of its state's status."""
        status = await cast("Awaitable[str | bytes | None]", r.hget(self.state_key(interaction_id), "status"))
        return serde.as_str(status) == "pending"

    async def open_caller_questions(self, r: Redis, interaction_ids: Sequence[str]) -> list[str]:
        """Those of ``interaction_ids`` still pending and addressed to the caller, in the order given."""
        async with r.pipeline() as pipe:
            for interaction_id in interaction_ids:
                pipe.hmget(self.state_key(interaction_id), ["status", "to"])
            asked = await pipe.execute()
        return [
            interaction_id
            for interaction_id, (status, to) in zip(interaction_ids, asked, strict=True)
            if (serde.as_str(status), serde.as_str(to)) == ("pending", "caller")
        ]

    async def withdrawn_mark(self, r: Redis, interaction_id: str) -> str | None:
        """The cause of ``interaction_id``'s withdrawn mark while the mark stands; ``None`` where none does."""
        return serde.as_str(await cast("Awaitable[str | bytes | None]", r.get(self.withdrawn_key(interaction_id))))

    async def get_state(self, r: Redis, interaction_id: str) -> InteractionState | None:
        # redis-py's async stubs type ``hgetall`` with the sync (non-awaitable)
        # return; it is awaitable at runtime.
        raw = await cast("Awaitable[dict[str | bytes, str | bytes]]", r.hgetall(self.state_key(interaction_id)))
        return serde.state_from_raw(raw)

    async def pending(self, r: Redis) -> list[PendingQuestion]:
        """The full pending-question set the paged list door serves, each with its place in the order.

        Ordered by ``pending_key`` score (the ``created_at`` of the question that
        made each group pending) then stream order within a group. Performs the same
        reconciliation an inline read would, so the door
        holds zero store-key knowledge:

        * a phantom group (its stream expired but it lingers in the index) is
          pruned from BOTH ``pending_key`` and ``pending_deadline_key`` and skipped,
          unless a question joined it since the read;
        * an answered or missing state is skipped;
        * an abandoned pending question (past its deadline — e.g. a SIGKILLed
          waiter whose cleanup never ran) is pruned via ``prune_pending`` and
          skipped, so the badge/list stay honest.

        Each group's per-entry state reads are batched into ONE pipeline (a single
        round trip for the group's open questions) rather than an N+1 of
        per-question ``HGETALL`` calls.
        """
        now = datetime.now(UTC)
        pending: list[PendingQuestion] = []
        for raw_group, group_score in await r.zrange(self.pending_key, 0, -1, withscores=True):
            group_id = serde.as_str(raw_group)
            group = SortedSetPosition(score=float(group_score), member=group_id)
            entries = await r.xrange(self.group_key(group_id))
            if not entries:
                # The group's stream expired but lingered in the indexes — prune
                # the phantom from both so the badge/list don't count it.
                await self._drop_phantom_group(r, group_id)
                continue
            requests = [
                InteractionRequest.model_validate_json(serde.as_str(fields.get("request") or fields.get(b"request")))
                for _entry_id, fields in entries
            ]
            places = [PendingPosition(group=group, entry_id=serde.as_str(entry_id)) for entry_id, _fields in entries]
            # One pipeline for the whole group's state hashes — no N+1.
            pipe = r.pipeline()
            for req in requests:
                pipe.hgetall(self.state_key(req.interaction_id))
            raw_states = await pipe.execute()
            for place, req, raw in zip(places, requests, raw_states, strict=True):
                state = serde.state_from_raw(raw)
                if state is None or state.status != "pending":
                    continue
                if _raw_field(raw, "to") == "caller":
                    # A caller ask is addressed to the parent run and is answered only
                    # by resuming it; it never appears on the user-facing pending list.
                    continue
                # An async park is NEVER pruned by this sync-deadline path: pruning
                # it would drop its continuation on the floor. Its lifetime is
                # governed by the expiry reaper (which fires the continuation) and
                # the idle TTL — so it always shows in the inbox until then.
                if state.request.mode != "async" and now >= state.request.timeout_at:
                    await self.prune_pending(r, req.interaction_id, group_id)
                    continue
                pending.append(PendingQuestion(position=place, request=req))
        return pending

    async def _drop_phantom_group(self, r: Redis, group_id: str) -> None:
        """Take a group with no stream off both pending indexes; one a question joined meanwhile stays."""
        group_key = self.group_key(group_id)
        async with r.pipeline() as pipe:
            await pipe.watch(group_key)
            if await pipe.exists(group_key):
                return
            pipe.multi()
            pipe.zrem(self.pending_key, group_id)
            pipe.zrem(self.pending_deadline_key, group_id)
            with contextlib.suppress(WatchError):
                await pipe.execute()

    async def list_parked_for(self, r: Redis, candidates: SubjectCandidates) -> list[dict[str, Any]]:
        """Every parked entry addressed to the run's subject — the union over its subject keys, de-duplicated.

        Reads the subject-parks set for each of ``candidates.by_kind``'s keys UNDER the run's own
        scope ``(target_kind, target_name)``, unions the members and de-duplicates by id.
        Scope equality is structural: a member only ever lives under a scope-keyed set, so a
        listing for one scope can never see another scope's parks even when the ``(kind, key)``
        matches. Each member is resolved to its full entry with a ``status``: ``asking`` (a pending
        caller/user ask), ``running`` (its continuation-due record stands — answered, resuming),
        ``finished``/``failed`` (a waiting outcome). A member whose backing record has vanished (a
        resolved run's stale membership) is skipped. The caller resumes only ``asking`` caller
        entries and takes ``finished``/``failed`` outcomes; the gate lives at the resume/take door.

        Oldest first: an ask by when it was asked, an outcome by when its run ended, an entry with
        neither last; ties by id.
        """
        seen: set[str] = set()
        members: list[str] = []
        for kind, key in candidates.by_kind.items():
            parks_key = self.subject_parks_key(candidates.target_kind, candidates.target_name, kind, key)
            for raw_member in await cast("Awaitable[set[str | bytes]]", r.smembers(parks_key)):
                member = serde.as_str(raw_member)
                if member not in seen:
                    seen.add(member)
                    members.append(member)
        dated: list[tuple[float, dict[str, Any]]] = []
        for member in members:
            found = await self._parked_entry(r, member)
            if found is not None:
                dated.append(found)
        dated.sort(key=lambda found: (found[0], found[1]["id"]))
        return [entry for _at_ms, entry in dated]

    async def _parked_entry(self, r: Redis, member: str) -> tuple[float, dict[str, Any]] | None:
        """``(at_ms, entry)`` of one subject-index member, or ``None`` when its record is gone.

        The full entry + ``status``, and the epoch milliseconds it is ordered by: infinity where it has no time.
        """
        raw_state = await cast("Awaitable[dict[str | bytes, str | bytes]]", r.hgetall(self.state_key(member)))
        if raw_state:
            fields = {serde.as_str(k): serde.as_str(v) for k, v in raw_state.items()}
            if fields.get("status") == "pending":
                return self._entry_from_state(member, fields, "asking")
            # Answered: it is ``running`` while its continuation-due record still stands.
            if await self._record_present(r, self.continuation_due_key(member)):
                return self._entry_from_state(member, fields, "running")
            # Answered and resolved with no due record and no outcome under this id — the
            # run moved on; nothing to list under this stale membership.
            return None
        # No state hash: an expired-state entry still resuming, or a waiting outcome
        # (keyed by the run's completion id, never a state hash).
        if await self._record_present(r, self.continuation_due_key(member)):
            return math.inf, {"id": member, "status": "running"}
        raw_outcome = await cast("Awaitable[dict[str | bytes, str | bytes]]", r.hgetall(self.outcome_key(member)))
        if raw_outcome:
            fields = {serde.as_str(k): serde.as_str(v) for k, v in raw_outcome.items()}
            return int(fields["created_at_ms"]), {
                "id": member,
                "status": fields["status"],
                "error" if fields["status"] == "failed" else "result": json.loads(fields["result"]),
            }
        return None

    async def outcome_waiting(self, r: Redis, completion_id: str) -> bool:
        """Whether a waiting outcome is still stored for ``completion_id`` (not yet taken or swept)."""
        return await self._record_present(r, self.outcome_key(completion_id))

    @staticmethod
    async def _record_present(r: Redis, key: str) -> bool:
        """Whether a hash record exists at ``key`` (a non-empty ``HGETALL``)."""
        raw = await cast("Awaitable[dict[str | bytes, str | bytes]]", r.hgetall(key))
        return bool(raw)

    @staticmethod
    def _entry_from_state(member: str, fields: dict[str, str], status: str) -> tuple[int, dict[str, Any]]:
        """``(asked_at_ms, entry)`` of a member's state hash, the parked-entry dict tagged with ``status``."""
        request = InteractionRequest.model_validate_json(fields["request"])
        return ttl.instant_ms(request.created_at), {
            "id": member,
            "status": status,
            "to": fields.get("to") or "user",
            "asked_by": json.loads(fields["asked_by"]) if fields.get("asked_by") is not None else None,
            "question": request.question,
            "answer_format": request.answer_format.value,
            "format_payload": request.format_payload,
            "payload": request.payload,
            "group_id": fields.get("group_id"),
            "created_at": request.created_at.isoformat(),
            "expiry_at": request.expiry_at.isoformat() if request.expiry_at is not None else None,
            "on_expiry": request.on_expiry,
            "thread_id": fields.get("thread_id"),
            "channel": request.channel,
            "recipient": request.recipient,
            "audience": request.audience,
            "media": [item.model_dump(mode="json") for item in request.media] if request.media is not None else None,
        }

    async def wait_for_reply(
        self, r: Redis, reply_key: str, timeout_seconds: float, grace_seconds: float
    ) -> InteractionResponse | None:
        """Block on the reply list ``reply_key`` up to ``timeout_seconds``.

        Returns the recorded response, or ``None`` when the budget elapses with no
        answer.

        The BLPOP blocks legitimately for the whole ``timeout_seconds``, so its
        connection carries no socket read timeout (the caller strips it). To keep
        a black-holed redis from wedging the loop task forever, the BLPOP is wrapped
        in an outer ``asyncio.wait_for(timeout_seconds + grace_seconds)``: ``grace``
        is the slack past the server-side block window, passed in by the caller (the
        store holds no settings). A timeout there means the connection is presumed
        stalled — a loud ``RuntimeError``, DISTINCT from the normal no-answer path
        (BLPOP nil -> ``None`` -> ``InteractionTimeoutError`` in the caller), which
        is unchanged.
        """
        # redis-py's async stubs type ``blpop`` with the sync (non-awaitable)
        # return and an ``int`` timeout; at runtime it is awaitable and accepts a
        # float (fractional-second) timeout. The value is passed through untouched
        # — casting it to ``int`` would truncate a sub-second budget to 0, which
        # BLPOP reads as "block forever". The ignore only silences the stub's
        # int-only ``timeout`` kwarg; redis supports a float timeout natively.
        try:
            result = await asyncio.wait_for(
                cast(
                    "Awaitable[tuple[Any, Any] | None]",
                    r.blpop([reply_key], timeout=timeout_seconds),  # type: ignore[arg-type]
                ),
                timeout=timeout_seconds + grace_seconds,
            )
        except TimeoutError as exc:
            raise RuntimeError(
                "interactions reply wait: redis BLPOP returned nothing within "
                f"budget+{grace_seconds}s grace — connection presumed stalled"
            ) from exc
        if result is None:
            return None
        _, value = result
        return InteractionResponse.model_validate_json(serde.as_str(value))
