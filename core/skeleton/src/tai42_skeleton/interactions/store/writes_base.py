"""The write primitives shared by the question-lifecycle mutations.

The open-slot index selector, the denormalized ``to`` reader, the subject-parks and run-parks leave
enqueuers, the run-parks TTL extend, the one prune of a pending question and the owed-settle enqueue
that the add, answer, prune and kill mutations all write through.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from redis.exceptions import WatchError
from tai42_contract.channels import SettlementEnd
from tai42_contract.interactions import InteractionResponse

from . import events, records, serde, ttl
from .address import ADDRESS_FIELDS, AskAddress
from .keys import _StoreKeys
from .reads import _text_fields

# Which door a park's answer/outcome is addressed to. ``"user"`` asks reserve from
# ``open_key`` under ``max_concurrent``; ``"caller"`` asks (and the waiting outcomes
# they leave) reserve from ``open_caller_key`` under ``max_concurrent_caller``. The two
# caps are independent. Denormalized onto the state hash (absent means ``"user"``) so a
# terminal claim / prune frees the RIGHT index member from a single ``hget``.
AskTo = Literal["user", "caller"]

# The state-hash fields a prune of a pending question writes from, in one HMGET.
_PRUNE_FIELDS = (
    "status",
    *ADDRESS_FIELDS,
    "media_ids",
    "thread_id",
    "to",
    "subjects",
    "run_delivery_id",
    "channel",
    "recipient",
    "sender_identity",
    "timeout_at",
)


@dataclass(frozen=True)
class CancelReply:
    """The reply a cancel leaves the question's waiting asker.

    ``response`` ends the wait as an answer does; ``blocking_grace_seconds`` is the slack past the deadline the
    asker's last read may take.
    """

    response: InteractionResponse
    blocking_grace_seconds: float


@dataclass(frozen=True)
class _PruneFields:
    """The denormalized state-hash fields a pending question's prune writes from (its pre-MULTI read).

    ``remaining`` is the group's post-decrement count (``None`` when the prune carries no group, so
    the count/pending-index cleanup is skipped — a subject-erase member reached without its group).
    ``entry_ids`` are the question's entries in its group's list.
    """

    to: AskTo
    address: AskAddress
    media_ids: list[str]
    park_thread_id: str | None
    subjects: str | None
    run_delivery_id: str | None
    channel: str | None
    recipient: str | None
    sender_identity: str | None
    timeout_at: datetime
    remaining: int | None
    entry_ids: list[str]


class _StoreWritesBase(_StoreKeys):
    """The addressing and subject-leave write helpers shared by every question-lifecycle mutation."""

    def _open_key_for(self, to: AskTo) -> str:
        """The open-slot ZSET a ``to``-addressed entry reserves from — the two caps are independent."""
        return self.open_caller_key if to == "caller" else self.open_key

    @staticmethod
    def _addressed_to(value: str | None) -> AskTo:
        """Read the denormalized ``to`` field: ``"caller"`` only when explicitly stamped, else ``"user"``."""
        return "caller" if value == "caller" else "user"

    def _queue_run_leave(self, pipe: Any, run_delivery_id: str | None, member: str) -> None:
        """Enqueue the ``SREM`` of ``member`` from its run's park index (nothing for a run-less park)."""
        if run_delivery_id is not None:
            pipe.srem(self.run_parks_key(run_delivery_id), member)

    def _queue_run_index_extend(self, pipe: Any, run_delivery_id: str, ttl_seconds: int) -> None:
        """Enqueue the set-or-extend of the run's park index TTL to ``ttl_seconds``, never shortening it."""
        run_parks_key = self.run_parks_key(run_delivery_id)
        pipe.expire(run_parks_key, ttl_seconds, nx=True)
        pipe.expire(run_parks_key, ttl_seconds, gt=True)

    def _queue_subject_leave(self, pipe: Any, subjects: str | None, member: str) -> None:
        """Enqueue the ``SREM`` of ``member`` from every subject-parks set the descriptor addresses."""
        if subjects is None:
            return
        for target_kind, target_name, kind, key in records.iter_subject_keys(json.loads(subjects)):
            pipe.srem(self.subject_parks_key(target_kind, target_name, kind, key), member)

    def _queue_reply(self, pipe: Any, interaction_id: str, response_json: str, reply_ttl: int) -> None:
        """Enqueue the reply that wakes the question's waiting asker, its list expiring after ``reply_ttl`` seconds."""
        reply_key = self.reply_key(interaction_id)
        pipe.rpush(reply_key, response_json)
        pipe.expire(reply_key, reply_ttl)

    def _queue_settle_due(
        self,
        pipe: Any,
        interaction_id: str,
        *,
        channel: str | None,
        recipient: str | None,
        sender_identity: str | None,
        to: AskTo,
        timeout_at: datetime,
        end: SettlementEnd,
        now_ms: int,
    ) -> None:
        """Enqueue the settle an end owes the question's delivering channel, where it owes one.

        Owed only for a question a channel delivered to a person (``to == "user"``) that ends before
        its deadline; past the deadline every hold the channel kept has lapsed. The record lapses at
        the deadline and joins the settle-due index due now.
        """
        deadline_ms = ttl.instant_ms(timeout_at)
        if channel is None or to != "user" or now_ms >= deadline_ms:
            return
        key = self.settle_due_key(interaction_id)
        pipe.hset(key, mapping=records._settle_due_mapping(channel, recipient, sender_identity, end, timeout_at))
        pipe.pexpireat(key, deadline_ms)
        pipe.zadd(self.settle_due_index_key, {interaction_id: now_ms})

    async def _read_prune_fields(
        self, pipe: Any, interaction_id: str, group_id: str | None, count: str | bytes | None
    ) -> _PruneFields:
        """Read what a pending question's prune writes from (pre-MULTI phase).

        Its denormalized fields in one HMGET, and its group's list once.
        ``count`` is the group's pending count, read before the question's status. A state no
        longer pending in this read changed under the caller's WATCH since its status read (it
        lapsed or resolved): raises ``WatchError``, so the caller's transaction loop reads again.
        """
        state_key = self.state_key(interaction_id)
        values = await cast("Awaitable[list[str | bytes | None]]", pipe.hmget(state_key, _PRUNE_FIELDS))
        state = {name: serde.as_str(value) for name, value in zip(_PRUNE_FIELDS, values, strict=True)}
        if state["status"] != "pending":
            await pipe.reset()
            raise WatchError(f"the state at {state_key!r} left pending between the prune's reads")
        remaining: int | None = None
        if group_id is not None:
            if count is None:
                # count_key is set-or-extended to cover the group's longest-lived state, so a live
                # (pending) state ALWAYS has a live count: a missing count is a torn index.
                raise RuntimeError(f"pending count missing for group {group_id!r} with a live state at {state_key!r}")
            remaining = int(count) - 1
        timeout_at = state["timeout_at"]
        if timeout_at is None:
            raise RuntimeError(f"pending state at {state_key!r} carries no denormalized deadline")
        media_ids = state["media_ids"]
        return _PruneFields(
            to=_StoreWritesBase._addressed_to(state["to"]),
            address=AskAddress.of_fields(state),
            media_ids=media_ids.split(",") if media_ids else [],
            park_thread_id=state["thread_id"],
            subjects=state["subjects"],
            run_delivery_id=state["run_delivery_id"],
            channel=state["channel"],
            recipient=state["recipient"],
            sender_identity=state["sender_identity"],
            timeout_at=datetime.fromisoformat(timeout_at),
            remaining=remaining,
            entry_ids=await self._read_entry_ids(pipe, group_id, interaction_id) if group_id is not None else [],
        )

    async def _read_entry_ids(self, pipe: Any, group_id: str, interaction_id: str) -> list[str]:
        """The ids of ``interaction_id``'s entries in its group's list (pre-MULTI phase): they are held nowhere else."""
        return [
            serde.as_str(entry_id)
            for entry_id, entry in await pipe.xrange(self.group_key(group_id))
            if _text_fields(entry)["interaction_id"] == interaction_id
        ]

    def _queue_prune(
        self,
        pipe: Any,
        interaction_id: str,
        group_id: str | None,
        prune: _PruneFields,
        *,
        reason: str | None,
        mark: str | None = None,
    ) -> None:
        """Enqueue a pending question's prune: its state, list entry, pending indexes, removed event and owed settle.

        A prune before the deadline withdraws the question, so it owes its delivering channel a
        ``withdrawn`` settle. The run index is the caller's: a kill keeps the member there until its
        kill-due record's clear. ``mark`` is the cause the question's withdrawn mark keeps until its
        deadline, ``None`` where the question leaves none.
        """
        now_ms = ttl.now_ms()
        remaining_ms = ttl.instant_ms(prune.timeout_at) - now_ms
        if mark is not None and remaining_ms > 0:
            pipe.set(self.withdrawn_key(interaction_id), mark, px=remaining_ms)
        pipe.delete(self.state_key(interaction_id))
        pipe.zrem(self._open_key_for(prune.to), interaction_id)
        # Drop any async-expiry member alongside the state (a no-op for a sync question, never a member).
        pipe.zrem(self.pending_expiry_key, interaction_id)
        if prune.park_thread_id is not None:
            pipe.srem(self.thread_parks_key(prune.park_thread_id), interaction_id)
        self._queue_subject_leave(pipe, prune.subjects, interaction_id)
        if prune.media_ids and group_id is not None:
            pipe.srem(self.media_index_key(group_id), *prune.media_ids)
        if group_id is not None:
            if prune.entry_ids:
                pipe.xdel(self.group_key(group_id), *prune.entry_ids)
            count_key = self.count_key(group_id)
            pipe.decr(count_key)
            if prune.remaining is not None and prune.remaining <= 0:  # the group's last open question
                pipe.zrem(self.pending_key, group_id)
                pipe.zrem(self.pending_deadline_key, group_id)
                pipe.delete(count_key)
        pipe.xadd(
            self.events_key,
            cast(
                "dict[Any, Any]",
                events._event_fields(
                    events.REMOVED_EVENT, interaction_id, group_id or "", prune.address, reason=reason
                ),
            ),
            maxlen=events._EVENTS_MAXLEN,
            approximate=True,
        )
        self._queue_settle_due(
            pipe,
            interaction_id,
            channel=prune.channel,
            recipient=prune.recipient,
            sender_identity=prune.sender_identity,
            to=prune.to,
            timeout_at=prune.timeout_at,
            end="withdrawn",
            now_ms=now_ms,
        )
