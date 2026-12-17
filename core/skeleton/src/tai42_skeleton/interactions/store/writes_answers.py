"""The atomic claims that resolve an ask — its answer, its withdrawal — and the continuation-due enqueue.

Claim-and-record an answer, or a withdrawal, under WATCH/MULTI, and — for an async park whose
continuation fires — enqueue the durable, consumer-agnostic continuation-due record in the same
transaction.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from redis.asyncio import Redis
from redis.exceptions import WatchError
from tai42_contract.interactions import InteractionResponse

from . import events, records, serde, ttl
from .address import ADDRESS_FIELDS, AskAddress
from .writes_base import AskTo, _StoreWritesBase

# The state-hash fields an answer claim reads, in one HMGET.
_ANSWER_CLAIM_FIELDS = (
    "status",
    "sensitive",
    *ADDRESS_FIELDS,
    "media_ids",
    "thread_id",
    "to",
    "subjects",
    "asked_by",
    "chain_keys",
    "delivery",
    "run_delivery_id",
    "deferred_binding",
    "run_input",
    "door_id",
    "session",
    "deferred_output_stages",
    "continuation_tool",
    "continuation_identity",
    "continuation_fingerprint",
    "continuation_state_context",
    "caller_ask_landing",
    "channel",
    "recipient",
    "sender_identity",
    "timeout_at",
)


@dataclass(frozen=True)
class _AnswerClaim:
    """The denormalized state-hash fields ``record_answer`` reads in its immediate (pre-MULTI) phase.

    Plus the group's post-decrement ``remaining`` count — the inputs the MULTI queue writes
    from.
    """

    sensitive: bool
    address: AskAddress
    media_ids: list[str]
    park_thread_id: str | None
    to: AskTo
    subjects: str | None
    asked_by: list[str] | None
    chain_keys: str | None
    delivery: str | None
    run_delivery_id: str | None
    continuation_tool: str | None
    continuation_identity: str | None
    continuation_fingerprint: str | None
    continuation_state_context: str | None
    caller_ask_landing: str | None
    deferred_binding: str | None
    run_input: str | None
    door_id: str | None
    session: str | None
    deferred_output_stages: str | None
    channel: str | None
    recipient: str | None
    sender_identity: str | None
    timeout_at: datetime
    remaining: int


class _StoreAnswerWrites(_StoreWritesBase):
    """The atomic answer claim and durable continuation-due enqueue."""

    async def record_answer(
        self,
        r: Redis,
        response: InteractionResponse,
        group_id: str,
        reply_ttl: int,
        ticket: str | None = None,
        ticket_ttl: int | None = None,
        continuation_horizon: int | None = None,
        continuation_first_attempt_at_ms: int | None = None,
    ) -> bool:
        """Atomically claim and record an answer.

        Marks answered, removes the open-index member, decrements the group's pending count
        (dropping the group from the index at zero), wakes the caller, appends the
        answered-event. The reply key gets a short TTL so a late answer to a timed-out question
        expires instead of resurrecting it.

        DURABLE CONTINUATION OUTBOX: when the resolved interaction is an async park
        (its denormalized ``continuation_tool`` field is present), the SAME MULTI also
        writes the durable, CONSUMER-AGNOSTIC continuation-due record + its next-attempt index
        member. The enqueue commits together with the ``answered`` state change, so a
        crash can never leave a claimed answer with no due-record. Every resolution door
        funnels through this claim, so all three (authenticated answer, callback answer,
        expiry reaper) are covered by construction. The caller supplies the horizon (the
        interactions idle TTL, in seconds) + first-attempt score; an async park resolved
        without them is a caller bug and raises, never a silent skip. A sync question writes
        no due-record.

        When ``ticket`` is given (the callback doors pass the resolved ticket +
        ``idle_ttl_seconds``): ``EXPIRE ticket_key ticket_ttl`` inside the MULTI,
        refreshing the idempotency window to match the answered state's lifetime
        so late provider retries still resolve the ticket and reach the
        already-answered path. The ticket is never deleted. The ``/answer`` and
        prune paths pass no ticket (no refresh).

        When the question was marked ``sensitive`` at ``add`` time, the answered
        state records ONLY ``{"status": "answered"}`` — the response body is never
        written into the durable hash. The reply-key RPUSH is unchanged, so the
        blocked waiter still receives the full answer; only the persisted record
        drops the body.

        Returns ``True`` when this call claimed the answer, ``False`` when the
        interaction was missing or already answered (a lost duplicate race) —
        in which case nothing is written and no caller is woken. An answer holding a
        non-finite float, which JSON cannot carry, raises
        :class:`~tai42_skeleton.utils.finite_json.NonFiniteNumberError` before anything is
        written.
        """
        if ticket is not None and ticket_ttl is None:
            raise ValueError("record_answer(): ticket given without ticket_ttl")
        response_json = serde.response_json(response)

        def queue(pipe: Any, claim: _AnswerClaim) -> None:
            self._queue_answer_writes(
                pipe,
                claim,
                response,
                response_json,
                group_id,
                reply_ttl,
                ticket,
                ticket_ttl,
                continuation_horizon,
                continuation_first_attempt_at_ms,
            )

        return await self._claim(
            r,
            response.interaction_id,
            group_id,
            queue,
            fires=True,
            due_timing=(continuation_horizon, continuation_first_attempt_at_ms),
        )

    async def record_withdrawal(
        self,
        r: Redis,
        response: InteractionResponse,
        group_id: str,
        *,
        cause: str,
        continuation_horizon: int | None = None,
        continuation_first_attempt_at_ms: int | None = None,
    ) -> bool:
        """Atomically claim a pending ask as withdrawn for ``cause``, the claim an answer makes.

        The state keeps ``{"status": "withdrawn", "withdrawn_cause": cause}`` and the response,
        the ask leaves every index an answer frees it from, and the removed event rides tagged
        ``cancelled`` for a person's cancel, ``withdrawn`` for every other cause. Given the
        continuation-due timing, an async park's continuation-due record is enqueued in the same
        MULTI with ``response`` (its ``answered_by`` the withdrawal's provenance), so its
        continuation fires as an answer's does; without it nothing fires. No caller is woken: a
        withdrawn ask has no answer.

        Returns ``True`` when this call withdrew the ask, ``False`` when it was missing or already
        resolved — nothing is written then. A response holding a non-finite float, which JSON
        cannot carry, raises :class:`~tai42_skeleton.utils.finite_json.NonFiniteNumberError`
        before anything is written.
        """
        if not cause.strip():
            raise ValueError("record_withdrawal(): a withdrawal names its cause")
        response_json = serde.response_json(response)
        fires = continuation_horizon is not None or continuation_first_attempt_at_ms is not None

        def queue(pipe: Any, claim: _AnswerClaim) -> None:
            interaction_id = response.interaction_id
            mapping = {"status": "withdrawn", "withdrawn_cause": cause}
            if not claim.sensitive:
                mapping["response"] = response_json
            reason = "cancelled" if cause == "cancelled" else "withdrawn"
            event = events._event_fields(events.REMOVED_EVENT, interaction_id, group_id, claim.address, reason=reason)
            self._queue_resolution(pipe, claim, interaction_id, group_id, mapping, event)
            if fires:
                self._queue_continuation_due(
                    pipe, claim, response, continuation_horizon, continuation_first_attempt_at_ms
                )

        return await self._claim(
            r,
            response.interaction_id,
            group_id,
            queue,
            fires=fires,
            due_timing=(continuation_horizon, continuation_first_attempt_at_ms),
        )

    async def mark_withdrawn_before_persist(self, r: Redis, interaction_id: str, cause: str, *, until_ms: int) -> bool:
        """Mark the ask ``interaction_id`` withdrawn for ``cause`` until ``until_ms``, where no state of it is held.

        The state's absence and the mark are one WATCHed MULTI, so a persist landing between them aborts the mark.
        ``False`` where the state is held, or ``until_ms`` has passed: nothing is written then.
        """
        if not cause.strip():
            raise ValueError("mark_withdrawn_before_persist(): a withdrawal names its cause")
        state_key = self.state_key(interaction_id)
        async with r.pipeline() as pipe:
            while True:
                try:
                    await pipe.watch(state_key)
                    remaining_ms = until_ms - ttl._now_ms()
                    if remaining_ms <= 0 or await pipe.exists(state_key):
                        await pipe.reset()
                        return False
                    pipe.multi()
                    pipe.set(self.withdrawn_key(interaction_id), cause, px=remaining_ms, nx=True)
                    await pipe.execute()
                except WatchError:
                    continue
                else:
                    return True

    async def _claim(
        self,
        r: Redis,
        interaction_id: str,
        group_id: str,
        queue: Any,
        *,
        fires: bool,
        due_timing: tuple[int | None, int | None],
    ) -> bool:
        """Read a pending ask's claim and queue its resolution in one WATCHed MULTI; ``False`` if not pending."""
        state_key = self.state_key(interaction_id)
        count_key = self.count_key(group_id)
        async with r.pipeline() as pipe:
            while True:
                try:
                    # Watch the count key too: a concurrent add() to the same
                    # group INCRs it, which must invalidate this transaction so
                    # the at-zero cleanup can't drop a group that just gained a
                    # new open question.
                    await pipe.watch(state_key, count_key)
                    claim = await self._read_answer_claim(
                        pipe, state_key, count_key, group_id, interaction_id, *due_timing, fires=fires
                    )
                    if claim is None:
                        await pipe.reset()
                        return False
                    pipe.multi()
                    queue(pipe, claim)
                    await pipe.execute()
                except WatchError:
                    continue
                else:
                    return True

    async def _read_answer_claim(
        self,
        pipe: Any,
        state_key: str,
        count_key: str,
        group_id: str,
        interaction_id: str,
        continuation_horizon: int | None,
        continuation_first_attempt_at_ms: int | None,
        *,
        fires: bool,
    ) -> _AnswerClaim | None:
        """Read + validate the denormalized fields the claim needs.

        Reads the group's count, then the status gate plus the denormalized ``sensitive``/
        address/``media_ids``/``thread_id``/``continuation_*`` fields in one HMGET, and
        derives the post-decrement ``remaining`` count,
        returning a frozen ``_AnswerClaim`` or ``None`` when the status is missing or resolved.
        ``fires`` says whether the resolution fires an async park's continuation, which then
        needs its continuation-due timing.
        MULTI queues, it cannot read — so this is the immediate (pre-MULTI) phase.
        """
        # The count is read BEFORE the state: ``count_key`` is set-or-extended to cover the
        # group's longest-lived state, so a count that has lapsed by now means any state still
        # read live after it is a torn index — while a state that lapses after this read (the
        # shared horizon passing mid-claim) reads as missing below, or aborts the WATCHed EXEC.
        current = await pipe.get(count_key)
        # Every field the claim needs comes from ONE read, so the claim sees one snapshot of
        # the state: never a live status beside fields of a state that lapsed in between.
        # redis-py's async stubs type pre-MULTI pipeline reads with the sync
        # (non-awaitable) return; the value is awaitable at runtime.
        values = await cast("Awaitable[list[str | bytes | None]]", pipe.hmget(state_key, _ANSWER_CLAIM_FIELDS))
        state = {name: serde.as_str(value) for name, value in zip(_ANSWER_CLAIM_FIELDS, values, strict=True)}
        status = state["status"]
        if status != "pending":
            return None
        if current is None:
            # A live (pending) state ALWAYS has a live count: a missing count is a torn
            # index, not a zero — raise, never guess.
            raise RuntimeError(f"pending count missing for group {group_id!r} with a live state {interaction_id!r}")
        sensitive = state["sensitive"] == "1"
        # The ask's address rides the answered event so the tail-only SSE gates the frame.
        address = AskAddress.of_fields(state)
        # The question's own media ids, from the denormalized ``media_ids`` field, so
        # the group's media index drops them as the question leaves pending.
        media_ids_field = state["media_ids"]
        media_ids = media_ids_field.split(",") if media_ids_field else []
        # The conversation thread this park is bound to, so the thread→interaction
        # reverse index drops this member. Absent for a sync question / unbound park.
        park_thread_id = state["thread_id"]
        # The ask's addressing, so the answer frees the RIGHT open-slot index (caller
        # vs user). Absent means the default ``"user"``.
        to = self._addressed_to(state["to"])
        # The subject descriptor + the run's delivery address/identity, denormalized at
        # add time: the continuation-due record copies delivery + run_delivery_id so a
        # detached redelivery binds the run's address without re-reading the request;
        # ``subjects`` rides the claim only so the record stays self-describing.
        subjects = state["subjects"]
        asked_by_field = state["asked_by"]
        asked_by = json.loads(asked_by_field) if asked_by_field is not None else None
        # The chained calls the park is nested under (JSON), copied onto the due record so the
        # reaper's redelivery deposits the same lineage the immediate drive does.
        chain_keys = state["chain_keys"]
        delivery = state["delivery"]
        run_delivery_id = state["run_delivery_id"]
        # The door's merged binding + the run input it saw + the door id, denormalized at add time:
        # the continuation-due record copies all three so the reaper's detached redelivery applies
        # the deferred UPDATES at the run's real terminal without re-reading the request.
        deferred_binding = state["deferred_binding"]
        run_input = state["run_input"]
        door_id = state["door_id"]
        # The captured preset output stages (JSON), copied the same way so the redelivery applies them.
        deferred_output_stages = state["deferred_output_stages"]
        # An async park carries a denormalized continuation tool + identity (+
        # fingerprint); their presence is the signal to enqueue the durable
        # continuation-due record in THIS claim's MULTI.
        continuation_tool = state["continuation_tool"]
        continuation_identity: str | None = None
        continuation_fingerprint: str | None = None
        continuation_state_context: str | None = None
        caller_ask_landing: str | None = None
        timeout_at = state["timeout_at"]
        if timeout_at is None:
            raise RuntimeError(f"pending state {interaction_id!r} carries no denormalized deadline")
        if continuation_tool is not None:
            continuation_identity = state["continuation_identity"]
            continuation_fingerprint = state["continuation_fingerprint"]
            continuation_state_context = state["continuation_state_context"]
            caller_ask_landing = state["caller_ask_landing"]
            if fires and (continuation_horizon is None or continuation_first_attempt_at_ms is None):
                raise RuntimeError(
                    f"async park {interaction_id!r} resolved without continuation-due timing "
                    "(caller must pass continuation_horizon + continuation_first_attempt_at_ms)"
                )
            if continuation_identity is None:
                raise RuntimeError(f"async park {interaction_id!r} missing denormalized continuation identity")
        return _AnswerClaim(
            sensitive=sensitive,
            address=address,
            media_ids=media_ids,
            park_thread_id=park_thread_id,
            to=to,
            subjects=subjects,
            asked_by=asked_by,
            chain_keys=chain_keys,
            delivery=delivery,
            run_delivery_id=run_delivery_id,
            continuation_tool=continuation_tool,
            continuation_identity=continuation_identity,
            continuation_fingerprint=continuation_fingerprint,
            continuation_state_context=continuation_state_context,
            caller_ask_landing=caller_ask_landing,
            deferred_binding=deferred_binding,
            run_input=run_input,
            door_id=door_id,
            session=state["session"],
            deferred_output_stages=deferred_output_stages,
            channel=state["channel"],
            recipient=state["recipient"],
            sender_identity=state["sender_identity"],
            timeout_at=datetime.fromisoformat(timeout_at),
            remaining=int(current) - 1,
        )

    def _queue_answer_writes(
        self,
        pipe: Any,
        claim: _AnswerClaim,
        response: InteractionResponse,
        response_json: str,
        group_id: str,
        reply_ttl: int,
        ticket: str | None,
        ticket_ttl: int | None,
        continuation_horizon: int | None,
        continuation_first_attempt_at_ms: int | None,
    ) -> None:
        """Enqueue the MULTI writes for a claimed answer.

        The answered state and the ask's leaving every index (:meth:`_queue_resolution`), the
        ticket + state refresh, the reply ``rpush`` + ``expire``, and the durable
        continuation-due outbox enqueue.
        """
        interaction_id = response.interaction_id
        state_key = self.state_key(interaction_id)
        reply_key = self.reply_key(interaction_id)
        # A sensitive question persists only the answered status — the body is
        # deliberately never written to the durable hash.
        answered_mapping = {"status": "answered"}
        if not claim.sensitive:
            answered_mapping["response"] = response_json
        event = events._event_fields(events.ANSWERED_EVENT, interaction_id, group_id, claim.address)
        self._queue_resolution(pipe, claim, interaction_id, group_id, answered_mapping, event)
        if ticket is not None:
            # ``ticket_ttl`` is guaranteed non-None here (guarded at the top); pin it
            # for the type checker.
            assert ticket_ttl is not None  # noqa: S101 (type-narrowing invariant guaranteed above; assert keeps the complexity floor)
            pipe.expire(self.ticket_key(ticket), ticket_ttl)
            # Refresh the state key to the same window as the ticket: the idempotent
            # already-answered path resolves the ticket AND reads the state, so a state
            # expiring before the ticket would turn a late provider retry into a 404.
            pipe.expire(state_key, ticket_ttl)
        pipe.rpush(reply_key, response_json)
        pipe.expire(reply_key, reply_ttl)
        if claim.continuation_tool is not None:
            self._queue_continuation_due(pipe, claim, response, continuation_horizon, continuation_first_attempt_at_ms)

    def _queue_resolution(
        self,
        pipe: Any,
        claim: _AnswerClaim,
        interaction_id: str,
        group_id: str,
        mapping: dict[str, str],
        event: dict[str, str],
    ) -> None:
        """Enqueue a resolved ask's state ``mapping``, its leaving every pending index, and its stream ``event``.

        The ``hset``, ``decr``, open/expiry/thread/media index removals, the event, the at-zero
        group cleanup, and the settle the end (``answered`` or ``withdrawn``, the ``mapping``'s
        status) owes a channel that delivered the question before its deadline.
        """
        state_key = self.state_key(interaction_id)
        count_key = self.count_key(group_id)
        pipe.hset(state_key, mapping=mapping)
        pipe.decr(count_key)
        # Free the ask's slot from the index it reserved from (caller vs user). The
        # subject index member is DELIBERATELY kept: the entry moves ``asking`` →
        # ``running`` (its continuation-due record) and stays listable until the run
        # terminates or is torn down.
        pipe.zrem(self._open_key_for(claim.to), interaction_id)
        # Drop any async-expiry member so the reaper never re-fires a resolved
        # question (a no-op for a sync question, never a member).
        pipe.zrem(self.pending_expiry_key, interaction_id)
        if claim.park_thread_id is not None:
            # Drop this park from its thread's reverse index in the SAME MULTI as the
            # expiry-member drop, so a thread delete racing this resolution can never
            # cancel an already-resolved park: both paths share this status gate.
            pipe.srem(self.thread_parks_key(claim.park_thread_id), interaction_id)
        if claim.media_ids:
            pipe.srem(self.media_index_key(group_id), *claim.media_ids)
        pipe.xadd(
            self.events_key,
            cast("dict[Any, Any]", event),
            maxlen=events._EVENTS_MAXLEN,
            approximate=True,
        )
        if claim.remaining <= 0:  # this was the group's last open question
            pipe.zrem(self.pending_key, group_id)
            pipe.zrem(self.pending_deadline_key, group_id)
            pipe.delete(count_key)
        self._queue_settle_due(
            pipe,
            interaction_id,
            channel=claim.channel,
            recipient=claim.recipient,
            sender_identity=claim.sender_identity,
            to=claim.to,
            timeout_at=claim.timeout_at,
            end="answered" if mapping["status"] == "answered" else "withdrawn",
            now_ms=ttl._now_ms(),
        )

    def _queue_continuation_due(
        self,
        pipe: Any,
        claim: _AnswerClaim,
        response: InteractionResponse,
        continuation_horizon: int | None,
        continuation_first_attempt_at_ms: int | None,
    ) -> None:
        """Enqueue the durable continuation-due outbox record ATOMICALLY with the claim.

        The answer rides the record so a redelivery survives even a sensitive park (whose body is
        dropped) and a since-expired state. The record's ``deadline_ms`` is the claim plus one
        ``continuation_horizon``; its TTL a backstop of :data:`~.records.CONTINUATION_DUE_TTL_HORIZONS`
        horizons, to which the run's index is set or extended, never shortened.
        """
        if claim.continuation_tool is None:
            raise AssertionError("a continuation-due record needs the park's continuation tool")
        # Validated non-None in the read phase; pin for the type checker.
        assert claim.continuation_identity is not None  # noqa: S101 (type-narrowing invariant guaranteed above; assert keeps the complexity floor)
        assert continuation_horizon is not None  # noqa: S101 (type-narrowing invariant guaranteed above; assert keeps the complexity floor)
        assert continuation_first_attempt_at_ms is not None  # noqa: S101 (type-narrowing invariant guaranteed above; assert keeps the complexity floor)
        interaction_id = response.interaction_id
        due_key = self.continuation_due_key(interaction_id)
        deadline_ms, due_ttl = ttl.owed_record_timing(continuation_horizon, records.CONTINUATION_DUE_TTL_HORIZONS)
        due_mapping = records._continuation_due_mapping(
            claim.continuation_tool,
            claim.continuation_identity,
            claim.continuation_fingerprint or "",
            response.answer,
            claim.continuation_state_context,
            claim.asked_by,
            claim.delivery,
            claim.run_delivery_id,
            claim.caller_ask_landing,
            claim.deferred_binding,
            claim.run_input,
            claim.door_id,
            claim.chain_keys,
            response.reply_to_medium_message_id,
            response.params,
            claim.deferred_output_stages,
            answered_by=response.answered_by,
            deadline_ms=deadline_ms,
            session=claim.session,
        )
        pipe.hset(due_key, mapping=due_mapping)
        pipe.expire(due_key, due_ttl)
        pipe.zadd(self.continuation_due_index_key, {interaction_id: continuation_first_attempt_at_ms})
        if claim.run_delivery_id is not None:
            self._queue_run_index_extend(pipe, claim.run_delivery_id, due_ttl)
