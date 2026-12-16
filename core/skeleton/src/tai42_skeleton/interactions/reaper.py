"""The async-park expiry reaper.

An async ``ask`` returns immediately with no blocking waiter, so nothing else
fires its expiry. This periodic loop scans the per-interaction expiry index and,
for each async park whose ``expiry_at`` has passed and that is still unanswered,
claims it ONCE — through the same atomic ``record_answer`` a human answer takes,
so an answer racing an expiry (or two reaper workers racing) resolves to exactly
one — and fires the stored continuation with the generic EXPIRY answer. The claim
drops the park from the expiry index. A due member with no pending park behind it
lapsed unresolved: it is logged at error, stated once as
``interactions_ask_expiry_abandoned``, and reconciled off the index.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis
from tai42_contract.interactions import PARK_COMPLETION_FAILED, InteractionRequest, InteractionResponse
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.interactions.park_index import DriveInProgressError

from tai42_skeleton.channels.settle import complete_owed_settle
from tai42_skeleton.hooks.platform_events import emit_platform_event
from tai42_skeleton.interactions.continuation_dispatch import (
    EXPIRY_ANSWER,
    EXPIRY_ANSWERED_BY,
    continuation_due_timing,
    dispatch_continuation,
    redeliver_continuation,
)
from tai42_skeleton.interactions.giveup_delivery import deliver_park_giveup, fire_and_deliver_resume_at_bound
from tai42_skeleton.interactions.kill import (
    EXPIRY_KILL_REASON,
    fire_and_deliver_kill_at_bound,
    kill_park,
    redeliver_kill,
)
from tai42_skeleton.interactions.settings import interactions_settings, interactions_store_configured
from tai42_skeleton.interactions.store import (
    CONTINUATION_DROPPED,
    KILL_ACT_ON_PENDING,
    KILL_DROPPED,
    SETTLE_DROPPED,
    ContinuationDue,
    InteractionStore,
    KillDue,
)

logger = logging.getLogger(__name__)

# The platform-event topic emitted when a parked ask expires UNANSWERED — the reaper
# has just claimed it by the EXPIRY sentinel. Core states the fact; a deployment wires a
# hook on this topic in config to decide what an operator sees. It RIDES ALONGSIDE the
# expiry continuation the reaper fires — it never perturbs the claim/continuation flow.
ASK_EXPIRED_UNANSWERED_EVENT_TOPIC = "interactions_ask_expired_unanswered"

# The platform-event topic emitted ONCE when a kill whose attempts never completed is closed at its
# bound — the lineage fired and the terminal delivered by the platform — or when its record aged out
# first (nothing delivered, ``run_delivery_id`` null). Best-effort, like the expiry event.
KILL_ABANDONED_EVENT_TOPIC = "interactions_kill_abandoned"

# The platform-event topic emitted ONCE when a resume never driven, whose give-up never completed, is
# closed at its bound, or when its record aged out first (``run_delivery_id`` null). Best-effort.
RESUME_ABANDONED_EVENT_TOPIC = "interactions_resume_abandoned"

# The platform-event topic emitted ONCE when a waiting outcome is dropped UNTAKEN — the retention
# sweep found it older than the retention horizon with no subject owner having taken the resumed
# run's result. Best-effort, like the other reaper events; core states the fact, a deployment wires a
# hook to decide what an operator sees.
OUTCOME_DROPPED_UNTAKEN_EVENT_TOPIC = "interactions_outcome_dropped_untaken"

# The platform-event topic emitted ONCE when an async park's expiry is PERMANENTLY abandoned — its
# keys aged out before the expiry reaper reached it, so no ``on_expiry`` action ran and no door
# terminal was committed. Best-effort, like the other reaper events; core states the fact, a
# deployment wires a hook to decide what an operator sees.
ASK_EXPIRY_ABANDONED_EVENT_TOPIC = "interactions_ask_expiry_abandoned"


async def _emit_ask_expired_unanswered(request: InteractionRequest, group_id: str, expired_at: datetime) -> None:
    """Emit the ``interactions_ask_expired_unanswered`` platform event ONCE for a just-claimed expired park.

    Core states the fact; a deployment wires a hook on this topic to decide what an
    operator sees. Best-effort through ``emit_platform_event``, so it never perturbs the reaper's
    claim/continuation flow or aborts the pass — the expiry continuation has already been
    dispatched when this runs.
    """
    payload = {
        "interaction_id": request.interaction_id,
        "group_id": group_id,
        "channel": request.channel,
        "recipient": request.recipient,
        "expired_at": expired_at.isoformat(),
    }
    await emit_platform_event(
        ASK_EXPIRED_UNANSWERED_EVENT_TOPIC, payload, failure_desc=f"for expired park {request.interaction_id}"
    )


async def _emit_ask_expiry_abandoned(interaction_id: str, expiry_at: datetime) -> None:
    """Emit ``interactions_ask_expiry_abandoned`` ONCE for an async park whose expiry was abandoned.

    Best-effort through ``emit_platform_event``, so it never perturbs the reaper pass.
    ``expiry_at`` is the park's deadline, read off its expiry-index member.
    """
    payload = {"interaction_id": interaction_id, "expiry_at": expiry_at.isoformat()}
    await emit_platform_event(
        ASK_EXPIRY_ABANDONED_EVENT_TOPIC, payload, failure_desc=f"for abandoned park {interaction_id}"
    )


async def _settle_unresolved_expiry(r: Redis, store: InteractionStore, interaction_id: str) -> None:
    """Close a due park this pass did not resolve: surface it once when it lapsed unresolved.

    The one exit of every expiry the reaper did not resolve. Removing the expiry-index member is
    the witness: every resolution (an answer claim, a kill prune, a cancel prune) removes the member
    in the same MULTI that ends the state, so a member this call still removes lapsed unresolved —
    it is logged at error and ``interactions_ask_expiry_abandoned`` is emitted, once, since the
    member is gone after it. A member a resolution already removed (one that raced the scan) leaves
    nothing to remove, and this returns quietly.
    """
    expiry_ms = await store.drop_expiry_member(r, interaction_id)
    if expiry_ms is None:
        return
    logger.error(
        "expiry of async park %s permanently abandoned: its keys aged out before the reaper reached it; "
        "no on_expiry action ran and no door terminal was committed",
        interaction_id,
    )
    await _emit_ask_expiry_abandoned(interaction_id, datetime.fromtimestamp(expiry_ms / 1000, UTC))


async def reap_expired_parks_once() -> int:
    """Run one reaper pass, resolving every due async park by expiry; return how many parks it resolved.

    A park is resolved by its ``on_expiry``: a ``resume`` claim fires the park's continuation, a kill
    fires none. An expiry settles no channel: what a channel keeps for a delivered question lapses
    with the question's deadline. A no-op (returns 0) when the interactions store is unconfigured —
    the feature is OFF and no park can exist.
    """
    if not interactions_store_configured():
        return 0
    store = InteractionStore(interactions_settings().key_prefix)
    resolved = 0
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        now = datetime.now(UTC)
        for interaction_id in await store.due_expiries(r, now):
            # Guard each member: one park that deterministically raises must not abort
            # the whole pass every interval and starve the others. Log loudly, continue;
            # a park its fault left unresolved is retried by the next pass.
            try:
                if await _reap_one_expired_park(r, store, interaction_id, now):
                    resolved += 1
            except Exception:
                logger.error(
                    "interactions expiry reaper failed on park %s; it is retried by the next pass",
                    interaction_id,
                    exc_info=True,
                )
    return resolved


async def _reap_one_expired_park(r: Redis, store: InteractionStore, interaction_id: str, now: datetime) -> bool:
    """Resolve a single due park by expiry; return whether this call resolved it.

    Branches on the park's stored ``on_expiry``: ``"kill"`` (the default) takes the whole run
    down through ``kill_park`` and delivers the run's single FAILED — a lapsed deadline is the run
    failing to finish; ``"resume"`` claims the park and fires its stored continuation with the
    generic expiry answer. The ``interactions_ask_expired_unanswered`` event is emitted once in
    BOTH. A boundary member (not yet due) is left for a later pass. Every other exit that resolves
    nothing — no pending async park behind the member, a kill that finds the park gone, a claim
    that commits nothing — goes through :func:`_settle_unresolved_expiry`, which surfaces a park
    that lapsed unresolved and stays quiet for one a racing resolution already closed.
    """
    state = await store.get_state(r, interaction_id)
    if state is None or state.status != "pending" or state.request.mode != "async" or state.request.expiry_at is None:
        await _settle_unresolved_expiry(r, store, interaction_id)
        return False
    if now < state.request.expiry_at:
        # Indexed but not yet due (a boundary member); leave it for a later pass.
        return False
    if state.request.on_expiry == "kill":
        # Expiry kills the whole run, but claims ONLY a park still pending at claim time: the kill
        # seam's atomic pending-gate (``KILL_ACT_ON_PENDING``) is the claim, so an answer that
        # committed between this read and the claim leaves the park to its own continuation — the
        # kill writes nothing, delivers no FAILED, and returns ``"answered"`` here (not ``"pruned"``),
        # so no expiry event fires either. On a genuine expiry ``kill_park`` prunes the park, fires
        # the driver teardown and delivers the run's single FAILED, and the expiry event is emitted.
        result = await kill_park(
            r,
            store,
            interaction_id,
            state.group_id,
            reason=EXPIRY_KILL_REASON,
            act_on=KILL_ACT_ON_PENDING,
            terminal=PARK_COMPLETION_FAILED,
        )
        if result == "gone":
            await _settle_unresolved_expiry(r, store, interaction_id)
            return False
        if result != "pruned":
            return False
        await _emit_ask_expired_unanswered(state.request, state.group_id, now)
        return True
    fingerprint = await store.continuation_fingerprint(r, interaction_id)
    response = InteractionResponse(
        interaction_id=interaction_id,
        answer=EXPIRY_ANSWER,
        answered_by=EXPIRY_ANSWERED_BY,
        answered_at=now,
    )
    # A late-answer reply key ≈ the remaining park budget; past expiry it
    # floors to 1s. The claim also drops the expiry-index member and, ATOMICALLY,
    # enqueues the durable continuation-due record.
    reply_ttl = max(1, int((state.request.timeout_at - now).total_seconds()))
    due_horizon, due_first_attempt_at_ms = continuation_due_timing(interactions_settings())
    claimed = await store.record_answer(
        r,
        response,
        state.group_id,
        reply_ttl,
        continuation_horizon=due_horizon,
        continuation_first_attempt_at_ms=due_first_attempt_at_ms,
    )
    if claimed:
        # Exactly-once: only the claim that committed fires. A human answer
        # (or a sibling reaper) that claimed first returns False here and its
        # own door fired the continuation.
        dispatch_continuation(store, state.request, fingerprint, response)
        # State the expiry as a best-effort platform event AFTER the continuation is
        # dispatched, so a hooks failure (swallowed inside) can never come between the
        # claim and the continuation fire. Rides alongside; never perturbs the flow.
        await _emit_ask_expired_unanswered(state.request, state.group_id, now)
        return True
    await _settle_unresolved_expiry(r, store, interaction_id)
    return False


async def _move_record_deadline(r: Redis, store: InteractionStore, due: ContinuationDue | KillDue) -> None:
    """An attempt on ``due`` met a live drive: move its deadline one horizon on, and do nothing else."""
    logger.info("interaction %s: a live drive turned its owed attempt away; its deadline moves", due.interaction_id)
    await store.mark_drive_alive(r, due, interactions_settings().idle_ttl_seconds)


def _now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


async def redeliver_due_continuations_once() -> int:
    """Run one pass over every due continuation-due record; return how many resumes it redelivered.

    Each due record is claimed with an advancing backoff and returned whole. Before its
    ``deadline_ms`` its resume is redelivered (``redeliver_continuation``). Past it, the give-up stage
    opens once (``giveup_since``, the backoff restarting at its base) and :func:`deliver_park_giveup`
    is attempted off the record: a live drive (``DriveInProgressError``) moves the deadline and
    nothing else happens; any other raise is logged. Then, the record standing and now at or past
    its deadline plus one horizon, the resume's dead letter closes it (:func:`_close_resume_at_bound`).
    A record that aged out (``CONTINUATION_DROPPED``) is logged at error and stated once as
    ``interactions_resume_abandoned`` with no run id. A no-op (returns 0) when the interactions
    store is unconfigured.
    """
    if not interactions_store_configured():
        return 0
    store = InteractionStore(interactions_settings().key_prefix)
    redelivered = 0
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        now = datetime.now(UTC)
        for interaction_id in await store.due_continuations(r, now):
            # Guard each member: one poison record must not abort the whole pass and
            # starve the rest. Log loudly, continue.
            try:
                if await _redeliver_one_continuation(r, store, interaction_id, now):
                    redelivered += 1
            except Exception:
                logger.error(
                    "interactions reaper failed redelivering continuation %s; skipping it this pass",
                    interaction_id,
                    exc_info=True,
                )
    return redelivered


async def _redeliver_one_continuation(r: Redis, store: InteractionStore, interaction_id: str, now: datetime) -> bool:
    """Claim one due continuation-due record and act on it; return whether its resume was redelivered."""
    settings = interactions_settings()
    backoff_base_ms = int(settings.redelivery_delay_seconds * 1000)
    horizon_ms = settings.idle_ttl_seconds * 1000
    due = await store.claim_continuation_retry(r, interaction_id, now, backoff_base_ms, horizon_ms)
    if due is None:
        return False
    if due is CONTINUATION_DROPPED:
        logger.error(
            "resume for interaction %s abandoned: its continuation-due record aged out before it was closed; "
            "nothing is delivered",
            interaction_id,
        )
        await _emit_resume_abandoned(interaction_id, None)
        return False
    now_ms = int(now.timestamp() * 1000)
    if due.giveup_since is None and now_ms < due.deadline_ms:
        redeliver_continuation(store, due)
        return True
    if due.giveup_since is None:
        await store.open_continuation_giveup(r, interaction_id, now_ms + backoff_base_ms)
    try:
        await deliver_park_giveup(store, due)
    except DriveInProgressError:
        await _move_record_deadline(r, store, due)
        return False
    except Exception:
        logger.error(
            "give-up of interaction %s failed; its record stands for the next attempt", interaction_id, exc_info=True
        )
    if await store.continuation_due_present(r, interaction_id) and _now_ms() >= due.deadline_ms + horizon_ms:
        await _close_resume_at_bound(r, store, due)
    return False


async def _close_resume_at_bound(r: Redis, store: InteractionStore, due: ContinuationDue) -> None:
    """Close the resume at its bound: its dead letter (:func:`fire_and_deliver_resume_at_bound`), its event, its clear.

    A live drive (``DriveInProgressError``) stops the close as it stops an attempt: the deadline
    moves and nothing else happens this pass. Then ``interactions_resume_abandoned`` is emitted, an
    error line is logged and the record is cleared. A raise at or after the delivery makes the record
    due at once, so the next pass repeats the close, and propagates.
    """
    try:
        await fire_and_deliver_resume_at_bound(store, due)
        await _emit_resume_abandoned(due.interaction_id, due.run_delivery_id)
        logger.error(
            "resume for interaction %s (run %s) abandoned at its bound: it was never driven and its give-up never "
            "completed; the platform closed it",
            due.interaction_id,
            due.run_delivery_id,
        )
        await store.clear_continuation_due(r, due.interaction_id)
    except DriveInProgressError:
        await _move_record_deadline(r, store, due)
    except Exception:
        await store.make_owed_record_due_now(r, due)
        raise


async def _emit_resume_abandoned(interaction_id: str, run_delivery_id: str | None) -> None:
    """Emit ``interactions_resume_abandoned`` ONCE for a resume closed at its bound or aged out.

    Best-effort through ``emit_platform_event``, so it never perturbs the reaper pass.
    ``run_delivery_id`` is ``None`` for a park with no run and where the record itself aged out.
    """
    payload = {"interaction_id": interaction_id, "run_delivery_id": run_delivery_id}
    await emit_platform_event(
        RESUME_ABANDONED_EVENT_TOPIC, payload, failure_desc=f"for abandoned resume {interaction_id}"
    )


async def _emit_kill_abandoned(interaction_id: str, run_delivery_id: str | None) -> None:
    """Emit ``interactions_kill_abandoned`` ONCE for a kill closed at its bound or aged out.

    Best-effort through ``emit_platform_event``, so it never perturbs the reaper pass.
    ``run_delivery_id`` is the killed run's identity read off the kill-due record; it is ``None``
    only when the record itself had already aged out.
    """
    payload = {"interaction_id": interaction_id, "run_delivery_id": run_delivery_id}
    await emit_platform_event(KILL_ABANDONED_EVENT_TOPIC, payload, failure_desc=f"for abandoned kill {interaction_id}")


async def redeliver_due_kills_once() -> int:
    """Run one pass over every due kill-due record; return how many kill attempts it made.

    Each due record is claimed with an advancing backoff and redelivered (:func:`redeliver_kill`:
    the run's parks revoked, the keys fired, the run's recorded terminal delivered, deduped by the
    run's ``completion_id``); a raise before the handlers is logged and the attempt counts. A live
    drive moves the record's deadline and nothing else happens. Otherwise, read after the attempt,
    the record standing and now at or past its ``deadline_ms``, the kill's dead letter closes it
    (:func:`_close_kill_at_bound`). A record that aged out (``KILL_DROPPED``) is logged at error and
    stated once as ``interactions_kill_abandoned`` with no run id. A no-op (returns 0) when the
    interactions store is unconfigured.
    """
    if not interactions_store_configured():
        return 0
    store = InteractionStore(interactions_settings().key_prefix)
    attempted = 0
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        now = datetime.now(UTC)
        for interaction_id in await store.due_kills(r, now):
            # Guard each member: one poison kill must not abort the whole pass. Log loudly, continue.
            try:
                if await _redeliver_one_kill(r, store, interaction_id, now):
                    attempted += 1
            except Exception:
                logger.error(
                    "interactions kill reaper failed redelivering kill %s; skipping it this pass",
                    interaction_id,
                    exc_info=True,
                )
    return attempted


async def _redeliver_one_kill(r: Redis, store: InteractionStore, interaction_id: str, now: datetime) -> bool:
    """Claim one due kill-due record and attempt it; return whether an attempt was made."""
    settings = interactions_settings()
    backoff_base_ms = int(settings.redelivery_delay_seconds * 1000)
    due = await store.claim_kill_retry(r, interaction_id, now, backoff_base_ms, settings.idle_ttl_seconds * 1000)
    if due is None:
        return False
    if due is KILL_DROPPED:
        logger.error(
            "whole-run kill for interaction %s abandoned: its kill-due record aged out before it was closed; "
            "no door terminal was committed",
            interaction_id,
        )
        await _emit_kill_abandoned(interaction_id, None)
        return False
    try:
        alive = await redeliver_kill(store, due)
    except Exception:
        logger.error(
            "whole-run kill for interaction %s failed before its handlers were asked; the attempt counts",
            interaction_id,
            exc_info=True,
        )
        alive = False
    if alive:
        await _move_record_deadline(r, store, due)
        return True
    standing = await store.read_kill_due(r, interaction_id)
    if standing is not None and _now_ms() >= standing.deadline_ms:
        await _close_kill_at_bound(r, store, standing)
    return True


async def _close_kill_at_bound(r: Redis, store: InteractionStore, due: KillDue) -> None:
    """Close the kill at its bound: its dead letter (:func:`fire_and_deliver_kill_at_bound`), its event, its clear.

    A live drive (``DriveInProgressError``) stops the close as it stops an attempt: the deadline
    moves and nothing else happens this pass. Then ``interactions_kill_abandoned`` is emitted, an
    error line is logged and the record is cleared. A raise at or after the delivery makes the record
    due at once, so the next pass repeats the close, and propagates.
    """
    try:
        await fire_and_deliver_kill_at_bound(store, due)
        await _emit_kill_abandoned(due.interaction_id, due.run_delivery_id)
        logger.error(
            "whole-run kill for interaction %s (run %s) closed at its bound: its attempts never completed; the "
            "platform fired its lineage and delivered its %s terminal",
            due.interaction_id,
            due.run_delivery_id,
            due.terminal,
        )
        await store.clear_kill_due(r, due.interaction_id)
    except DriveInProgressError:
        await _move_record_deadline(r, store, due)
    except Exception:
        await store.make_owed_record_due_now(r, due)
        raise


async def redeliver_due_settles_once() -> int:
    """Run one settle redelivery pass, completing every due settle-due record; return how many it completed.

    A settle-due record stands until the channel accepted the settle: a door's channel fault, a
    delivery still running when the end committed, or a worker lost before its delivery reported
    its exit leaves it. Each due member is claimed with an advancing backoff and completed through
    :func:`complete_owed_settle`, which decides a record past its deadline, leaves it to a delivery
    still running and keeps it on a channel fault; a record that lapsed before a pass reached it
    leaves an orphan member, reconciled off at WARNING. A no-op (returns 0) when the interactions
    store is unconfigured.
    """
    if not interactions_store_configured():
        return 0
    store = InteractionStore(interactions_settings().key_prefix)
    completed = 0
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        now = datetime.now(UTC)
        backoff_base_ms = int(interactions_settings().expiry_reaper_interval_seconds * 1000)
        backoff_cap_ms = interactions_settings().idle_ttl_seconds * 1000
        for interaction_id in await store.due_settles(r, now):
            # Guard each member: one poison record must not abort the whole pass. Log loudly, continue.
            try:
                owed = await store.claim_settle_retry(r, interaction_id, now, backoff_base_ms, backoff_cap_ms)
                if owed is None:
                    continue
                if owed is SETTLE_DROPPED:
                    logger.warning(
                        "the channel settle owed for interaction %s lapsed with its deadline before it was "
                        "completed; the channel's hold lapsed with it",
                        interaction_id,
                    )
                    continue
                if await complete_owed_settle(r, store, interaction_id):
                    completed += 1
            except Exception:
                logger.error(
                    "interactions reaper failed completing the settle of %s; skipping it this pass",
                    interaction_id,
                    exc_info=True,
                )
    return completed


async def _emit_outcome_dropped_untaken(
    completion_id: str,
    *,
    interaction_id: str | None,
    run_delivery_id: str | None,
    subjects: dict[str, Any] | None,
) -> None:
    """Emit ``interactions_outcome_dropped_untaken`` ONCE for a dropped, never-taken waiting outcome.

    Best-effort through ``emit_platform_event``, so it never perturbs the sweep pass. Carries the run
    identity the outcome row stored. ``interaction_id``/``run_delivery_id``/
    ``subjects`` are ``None`` when the row was claimed for the drop but carried no such field, or when
    the row already left through its Redis TTL backstop and only its orphaned index member remained.
    """
    payload = {
        "completion_id": completion_id,
        "interaction_id": interaction_id,
        "run_delivery_id": run_delivery_id,
        "subjects": subjects,
    }
    await emit_platform_event(
        OUTCOME_DROPPED_UNTAKEN_EVENT_TOPIC, payload, failure_desc=f"for dropped outcome {completion_id}"
    )


async def sweep_untaken_outcomes_once() -> int:
    """Run one retention sweep dropping every waiting outcome past the retention horizon; return how many dropped.

    A resumed run's terminal parked for its subject (a waiting outcome) is taken by the subject owner
    when it next runs; one never taken must not linger past the retention horizon. Each aged outcome is
    dropped ATOMICALLY through ``claim_outcome`` — a racing subject-owner take or a concurrent sweep
    pass resolves to exactly one winner, so the drop event fires ONCE and a taken outcome never fires
    it — with ``interactions_outcome_dropped_untaken`` emitted and an error logged, so an aged outcome
    always leaves through this loud path rather than a silent Redis TTL delete (the TTL is only a
    backstop past the horizon). If a row DID already leave through that backstop, its no-TTL retention
    member is orphaned; the sweep reconciles the index and drops it just as loudly (with only the
    completion id the member carries), so the silent loss is still reported once and the orphan never
    lingers. A no-op (returns 0) when the interactions store is unconfigured.
    """
    if not interactions_store_configured():
        return 0
    store = InteractionStore(interactions_settings().key_prefix)
    dropped = 0
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        now = datetime.now(UTC)
        for completion_id in await store.due_untaken_outcomes(r, now, interactions_settings().idle_ttl_seconds):
            # Guard each member: one poison outcome must not abort the whole pass. Log loudly, continue.
            try:
                outcome = await store.claim_outcome(r, completion_id)
                if outcome is None:
                    # No row: either a subject-owner take or a racing sweep already claimed it (both
                    # drop the retention member in the same step — nothing to do), OR the row left
                    # through its Redis TTL backstop, orphaning the no-TTL retention member so this
                    # sweep keeps re-reading it. Reconcile the index; the caller that actually removed
                    # the member lost the outcome to the silent backstop — the exact loss this sweep
                    # exists to catch — so it drops loudly here with only the ids the member carries.
                    if await store.reconcile_orphan_outcome(r, completion_id):
                        logger.error(
                            "waiting outcome %s left through its Redis TTL backstop before the "
                            "retention sweep took it; no subject owner ever took the resumed run's "
                            "result and its retention-index member was orphaned",
                            completion_id,
                        )
                        await _emit_outcome_dropped_untaken(
                            completion_id, interaction_id=None, run_delivery_id=None, subjects=None
                        )
                        dropped += 1
                    continue
                logger.error(
                    "waiting outcome %s dropped untaken past its retention horizon; no subject owner "
                    "ever took the resumed run's result",
                    completion_id,
                )
                await _emit_outcome_dropped_untaken(
                    outcome.completion_id,
                    interaction_id=outcome.interaction_id,
                    run_delivery_id=outcome.run_delivery_id,
                    subjects=outcome.subjects,
                )
                dropped += 1
            except Exception:
                logger.error(
                    "interactions retention sweep failed dropping outcome %s; skipping it this pass",
                    completion_id,
                    exc_info=True,
                )
    return dropped


async def run_expiry_reaper_loop() -> None:
    """Run the expiry reaper until cancelled.

    Each pass sleeps the configured interval, then (1) resolves every due async park by
    expiry, (2) redelivers every stale continuation-due record whose ``run_tool``
    never returned, gives it up past its deadline and closes it at its bound, (3) redelivers every
    stale kill-due record whose teardown or terminal delivery never committed and closes it at its
    bound, (4) completes every channel settle still owed, and (5) drops every
    waiting outcome no subject owner took past the retention horizon. A per-pass error is logged
    loudly and the loop survives to the next interval — a silently dead reaper would strand every
    async park past its expiry, every crash-orphaned resume, every half-finished kill, every owed
    settle AND every untaken outcome, the exact failures this loop removes — while a cancellation
    (shutdown) propagates for a clean exit.
    """
    while True:
        await asyncio.sleep(interactions_settings().expiry_reaper_interval_seconds)
        try:
            resolved = await reap_expired_parks_once()
            if resolved:
                logger.info("interactions expiry reaper resolved %d park(s) by expiry", resolved)
            redelivered = await redeliver_due_continuations_once()
            if redelivered:
                logger.info("interactions reaper redelivered %d durable continuation(s)", redelivered)
            kills = await redeliver_due_kills_once()
            if kills:
                logger.info("interactions reaper redelivered %d durable kill(s)", kills)
            settles = await redeliver_due_settles_once()
            if settles:
                logger.info("interactions reaper completed %d owed channel settle(s)", settles)
            outcomes_dropped = await sweep_untaken_outcomes_once()
            if outcomes_dropped:
                logger.info("interactions reaper dropped %d untaken waiting outcome(s)", outcomes_dropped)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("interactions expiry reaper pass failed; retrying next interval", exc_info=True)
