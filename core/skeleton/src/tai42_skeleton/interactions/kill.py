"""The whole-run kill: the one teardown seam every withdrawal door routes through.

A kill ends the run a ``run_delivery_id`` names, with every run whose questions are stored under that id.
``kill_park`` takes the run of the park a door names down for good: nothing of the run is resumed,
nothing of it parks again, and the one terminal the kill delivers is the one the door named —
``withdrawn`` for a deliberate takedown (a cancel, an erase of the run's thread, route or person;
nothing is said to the person), ``failed`` for a lapse. It is the ONE seam the teardown doors
share — the cancel doors, the expiry reaper's ``on_expiry="kill"`` branch, and the conversation
thread/person/route deletes (through :func:`kill_members`) — so the behavior is built once and
every door reaches it.

Per kill, in order:

* the revoke of the named park (``enqueue_kill``): a status-gated prune of the park, an
  UNCONDITIONAL clear of its continuation-due record, the run's taken-down mark, and a durable
  kill-due record carrying the run's copied delivery identity, its
  continuation tool and the door's terminal. A raise here propagates to the door. A pruned park
  delivered over a channel before its deadline owes that channel a settle, written by the prune
  with its own record and completed at once (``complete_owed_settle``) where the channel is
  reachable, by the reaper's settle leg otherwise — never a condition of the teardown;
* the revoke of every OTHER park of the run, read off the run index (``run_members``), the same
  way — so every park of the run is revoked before any driver is told;
* the completion of each revoked park's kill-due record: what its park turn held for the run's
  reply finished unmade (the run ends without one); the park killed through the kit
  (:func:`tai42_kit.interactions.park_wait.kill`), which ends the step the park belongs to and every
  waiter of it that is the run's own, each by its own driver, and tells every other waiter the step
  failed: that run goes on and ends at its own door;
  then the door's terminal delivered through the platform ladder (``deliver_terminal``),
  keyed by the run's ``completion_id`` so it lands once; then the record cleared, the park leaving
  the run index with it. A completion that cannot finish (a live drive, a driver not ready, a key
  nobody owns yet, any fault) is logged and keeps its record for the reaper's redelivery; the door
  is not failed.

:func:`abort_parked_step` goes the same way for one step alone: its parks are revoked, the step ends
aborted, every run waiting for it is told, and no terminal is delivered, the run going on in them.

The run's taken-down mark makes the facet refuse every resume face of the run and the park seam
refuse every new park of it, so a drive already in flight when the kill lands ends without
delivering or asking again.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any, Final

from tai42_contract.interactions import PARK_COMPLETION_FAILED
from tai42_contract.states import SubjectCandidates
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.interactions.park_adoption import is_chained_park_key
from tai42_kit.interactions.park_drivers import ParkKillNotReadyError
from tai42_kit.interactions.park_index import DriveInProgressError
from tai42_kit.interactions.park_wait import WaiterNotParkedError, barrier_where_run_stands, kill
from tai42_kit.interactions.park_waited import live_barrier

from tai42_skeleton.authz.refusals import IdentityBindError
from tai42_skeleton.channels.settle import complete_owed_settle
from tai42_skeleton.interactions.bound_raise import log_raise_and_go_on_at_bound
from tai42_skeleton.interactions.cancel_response import cancel_response
from tai42_skeleton.interactions.continuation_frame import continuation_frame
from tai42_skeleton.interactions.delivery_ladder import deliver_terminal, leave_running_membership
from tai42_skeleton.interactions.park_turn_writes import finish_turn_writes_unmade, held_turn
from tai42_skeleton.interactions.settings import interactions_settings, interactions_store_configured
from tai42_skeleton.interactions.store import (
    KILL_ACT_ON_ANY,
    KILL_ACT_ON_PENDING,
    CancelReply,
    InteractionStore,
    KillDue,
    PruneResult,
    ttl,
)
from tai42_skeleton.runs.chokepoint import resume_origin

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = logging.getLogger(__name__)

# The terminal outcome the platform delivers for a killed run. A delivery tool ignores this
# ``result`` (it surfaces a ``failed`` status as its uniform notice and delivers nothing for
# ``withdrawn``); a subject-tracked ``failed`` kill stores it as the failure a subject owner reads.
# Carries the removal reason for observability.
_KILL_OUTCOME_KEY: Final[str] = "tai42:run_killed"

#: The reason an expiry's kill tags its removal and kill-due record with.
EXPIRY_KILL_REASON: Final[str] = "expired"


def _candidates(subjects: dict[str, Any] | None) -> SubjectCandidates | None:
    """Rebuild the ``SubjectCandidates`` a killed run's terminal subject-tracks under; ``None`` when receiver-less."""
    if subjects is None:
        return None
    return SubjectCandidates(
        target_kind=subjects["target_kind"], target_name=subjects["target_name"], by_kind=subjects["by_kind"]
    )


async def _revoke(
    r: Redis,
    store: InteractionStore,
    interaction_id: str,
    group_id: str | None,
    *,
    reason: str,
    terminal: str | None,
    act_on: frozenset[str],
    marks_withdrawn: bool,
) -> tuple[PruneResult, KillDue | None]:
    """Revoke one park at the platform; return the store outcome and the kill-due record written, if any.

    A waiting outcome (a completed run's result) is dropped — no run to end, no channel
    reservation, no record. A run-less park (a sync question, or one that carried no run-delivery
    context) is pruned, its waiting asker told of the cancel — no run to end, no record. Any other
    kind, a run waiting on a chained call among them, goes through ``enqueue_kill`` (prune, ticket
    clear, the run's taken-down mark unless the step alone is ended (no ``terminal``), the kill-due
    record, and with ``marks_withdrawn`` the pruned question's withdrawn mark); the returned :class:`KillDue` is the
    record that MULTI wrote. Either prune completes the settle it owes the park's channel.
    ``"gone"`` and a door's ``"skipped"`` write nothing and return no record (``"skipped"`` is
    reported as the ``"answered"`` state the park now holds). A raise of the store propagates.
    """
    target = await store.read_kill_target(r, interaction_id)
    if target is None:
        return "gone", None
    if target.kind == "outcome":
        await store.delete_outcome(r, interaction_id)
        return "pruned", None
    if target.run_delivery_id is None:
        result = await store.prune_pending(
            r,
            interaction_id,
            group_id or target.group_id or "",
            reason=reason,
            cancel_reply=CancelReply(cancel_response(interaction_id), interactions_settings().blocking_grace_seconds),
        )
        if result == "pruned":
            await complete_owed_settle(r, store, interaction_id)
        return result, None

    horizon = interactions_settings().idle_ttl_seconds
    first_attempt_at_ms = ttl.now_ms() + int(interactions_settings().redelivery_delay_seconds * 1000)
    result, due = await store.enqueue_kill(
        r,
        interaction_id,
        group_id if group_id is not None else target.group_id,
        delivery=target.delivery,
        run_delivery_id=target.run_delivery_id,
        subjects=target.subjects,
        reason=reason,
        terminal=terminal,
        continuation_tool=target.continuation_tool,
        identity=target.identity,
        fingerprint=target.fingerprint,
        state_context=target.state_context,
        horizon=horizon,
        first_attempt_at_ms=first_attempt_at_ms,
        act_on=act_on,
        marks_withdrawn=marks_withdrawn,
    )
    if result == "skipped":
        # A single-park door on a park answered in the claim window: nothing was written, the run
        # keeps resuming under its own continuation.
        return "answered", None
    if result == "pruned":
        await complete_owed_settle(r, store, interaction_id)
    return result, due


@asynccontextmanager
async def _kill_frame(due: KillDue) -> AsyncIterator[Exception | None]:
    """The frame a kill's acts run in: its park as the origin and, where it captured one, the park's continuation frame.

    Yields what refused the continuation frame, ``None`` where nothing did: the acts then run without it, each run told
    going on in its own.
    """
    async with AsyncExitStack() as frame:
        refusal: Exception | None = None
        if due.identity is not None:
            try:
                await frame.enter_async_context(
                    continuation_frame(due.identity, due.fingerprint, due.state_context, ())
                )
            except Exception as exc:
                refusal = exc
        with resume_origin(due.interaction_id):
            yield refusal


async def _kill_park_step(due: KillDue, *, at_bound: bool) -> None:
    """Kill the park through the kit, the driver that binds its continuation owning it.

    A run's kill takes down the run's own waiters and tells any other; a step's abort tells every waiter. A raise goes
    as :func:`log_raise_and_go_on_at_bound` says.
    """
    with log_raise_and_go_on_at_bound(
        at_bound, logger, "closing park %s at its bound: its kill failed; the close goes on", due.interaction_id
    ):
        await kill(
            due.interaction_id,
            due.reason,
            continuation_tool=due.continuation_tool,
            run_delivery_id=None if due.terminal is None else due.run_delivery_id,
        )


async def _finish_unmade(due: KillDue, *, at_bound: bool) -> None:
    """Finish unmade what the park turn of ``due`` held for the killed run's reply: the run ends without one."""
    with log_raise_and_go_on_at_bound(
        at_bound,
        logger,
        "closing the kill of %s at its bound: finishing its turn's held writes failed; the close goes on",
        due.interaction_id,
    ):
        await finish_turn_writes_unmade(held_turn(due.state_context))


async def _end_killed_park(store: InteractionStore, due: KillDue, *, at_bound: bool) -> None:
    """The kill's completion sequence: the turn's held writes finished unmade, the park killed, the terminal delivered.

    The killed run ends without a reply, so what its park turn held for that reply is finished
    unmade (:func:`_finish_unmade`) before any driver is told; then the park is killed
    (:func:`_kill_park_step`); then the run's terminal is delivered, keyed by
    the run's ``completion_id``, so it lands once across every record of the run. The kill and the
    delivery run in the kill's frame (:func:`_kill_frame`). An addressed run whose identity the
    builder refuses has its address told nothing (:func:`_abandon_unbound_terminal`); any other
    fault of the bind raises once the park is killed. A step's abort (no ``terminal``) kills the park's
    step alone: its run goes on, its turn's writes and its terminal still to come.

    A completion (``at_bound`` false) propagates every raise. At the bound a raise before the
    delivery is logged and the sequence goes on, a live drive's :class:`DriveInProgressError` aside;
    a raise of the delivery propagates.
    """
    addressed = due.delivery is not None and due.delivery.tool is not None
    if due.terminal is not None:
        await _finish_unmade(due, at_bound=at_bound)
    async with _kill_frame(due) as refusal:
        await _kill_park_step(due, at_bound=at_bound)
        if due.terminal is None:
            return
        if addressed and due.identity is None:
            raise RuntimeError(
                f"kill of interaction {due.interaction_id!r}: an addressed run carries no continuation identity"
            )
        if refusal is not None and not isinstance(refusal, IdentityBindError):
            raise refusal
        if addressed and refusal is not None:
            await _abandon_unbound_terminal(store, due, refusal)
            return
        await deliver_terminal(
            store,
            interaction_id=due.interaction_id,
            outcome={_KILL_OUTCOME_KEY: due.reason},
            status=due.terminal,
            delivery=due.delivery,
            run_delivery_id=due.run_delivery_id,
            candidates=_candidates(due.subjects),
        )


async def _complete_kill(r: Redis, store: InteractionStore, due: KillDue) -> None:
    """Complete ``due``'s kill (:func:`_end_killed_park`), then clear its record; a raise propagates."""
    await _end_killed_park(store, due, at_bound=False)
    await store.clear_kill_due(r, due.interaction_id)


async def kill_and_deliver_at_bound(store: InteractionStore, due: KillDue) -> None:
    """The kill's dead letter: :func:`_end_killed_park` at the bound, the park killed again; the record stands.

    A raise before the delivery is logged and the close goes on; a live drive's
    :class:`DriveInProgressError` and a raise of the delivery propagate, the record standing.
    """
    await _end_killed_park(store, due, at_bound=True)


async def _abandon_unbound_terminal(store: InteractionStore, due: KillDue, refusal: IdentityBindError) -> None:
    """Close a killed run whose identity cannot be bound to tell its address its terminal.

    The terminal is not re-told: the address is not fired and no outcome is written; the run's
    ``running`` membership leaves the subject index. Logged once at error, the module's terminus.
    """
    await leave_running_membership(store, interaction_id=due.interaction_id, candidates=_candidates(due.subjects))
    logger.error(
        "whole-run kill of %s (run %s): its %s terminal is not delivered to its address %r: %s",
        due.interaction_id,
        due.run_delivery_id,
        due.terminal,
        due.delivery.tool if due.delivery is not None else None,
        refusal,
    )


async def _parks_reached(r: Redis, store: InteractionStore, due: KillDue) -> Sequence[str]:
    """The parks ``due``'s kill reaches: every one of its run, or those of its park's step for a step's abort.

    That step is the one its run stands on now: where the run parked again since, the step it parked on next.
    """
    if due.terminal is None:
        barrier = await barrier_where_run_stands(due.interaction_id)
        return () if barrier is None else tuple(barrier.expected)
    return () if due.run_delivery_id is None else await store.run_members(r, due.run_delivery_id)


async def _revoke_others(r: Redis, store: InteractionStore, due: KillDue, walked: set[str]) -> list[KillDue]:
    """Revoke every park ``due``'s kill reaches that is not in ``walked``; the kill-due records written."""
    written: list[KillDue] = []
    for member in await _parks_reached(r, store, due):
        if member in walked:
            continue
        walked.add(member)
        _, member_due = await _revoke(
            r,
            store,
            member,
            None,
            reason=due.reason,
            terminal=due.terminal,
            act_on=KILL_ACT_ON_ANY,
            marks_withdrawn=due.marks_withdrawn,
        )
        if member_due is not None:
            written.append(member_due)
    return written


async def _complete_or_keep(r: Redis, store: InteractionStore, due: KillDue, *, redelivered: bool) -> bool:
    """Complete ``due``'s kill, or log why its record stands; return whether a live drive turned it away.

    One that found a waiting run not parked yet owes that run the end: its record is made due at once,
    but where ``redelivered`` leaves it at the backoff of the reaper's claim.
    """
    try:
        await _complete_kill(r, store, due)
    except DriveInProgressError as exc:
        logger.info("kill of %s: a live drive holds it (%s); its kill-due record stands", due.interaction_id, exc)
        return True
    except WaiterNotParkedError as exc:
        logger.info("kill of %s: %s; it is told once it has", due.interaction_id, exc)
        if not redelivered:
            await store.make_owed_record_due_now(r, due)
    except ParkKillNotReadyError as exc:
        logger.warning(
            "kill of %s is not ready (%s); its kill-due record stands and the reaper redelivers it",
            due.interaction_id,
            exc,
        )
    except Exception:
        logger.exception(
            "completing the kill of %s failed; its kill-due record stands and the reaper redelivers it",
            due.interaction_id,
        )
    return False


async def _finish_kill(
    r: Redis, store: InteractionStore, due: KillDue, walked: set[str], *, redelivered: bool = False
) -> bool:
    """Revoke every other park ``due``'s kill reaches, then complete every revoked park's kill-due record.

    Every such park (:func:`_parks_reached`) not in ``walked`` is revoked first, so no
    driver is told before the platform holds nothing of them open. Each record is then
    completed (:func:`_complete_or_keep`). Nothing here fails the caller: a completion that cannot
    end now keeps its own record, and a raise while revoking keeps ``due``'s — the reaper redelivers
    each and the redelivery re-reads the parks. Returns whether a live drive turned ``due``'s own
    completion away.
    """
    alive = False
    try:
        for each in [due, *await _revoke_others(r, store, due, walked)]:
            turned_away = await _complete_or_keep(r, store, each, redelivered=redelivered)
            alive = alive or (turned_away and each is due)
    except Exception:
        logger.exception(
            "whole-run kill of %s: revoking the run's parks failed; its kill-due record stands and the reaper "
            "redelivers it",
            due.interaction_id,
        )
    return alive


async def kill_park(
    r: Redis,
    store: InteractionStore,
    interaction_id: str,
    group_id: str | None,
    *,
    reason: str,
    act_on: frozenset[str] = KILL_ACT_ON_ANY,
    terminal: str = PARK_COMPLETION_FAILED,
    walked: set[str] | None = None,
    marks_withdrawn: bool = False,
) -> PruneResult:
    """Take ``interaction_id``'s run down and deliver its single ``terminal``; return the named park's outcome.

    ``"pruned"`` when a pending park was torn down (or a waiting outcome / running entry cleared),
    ``"answered"`` when only an already-answered park's continuation-due was cleared, ``"gone"``
    when nothing live named the id. ``group_id`` may be ``None`` — the pending park's own group is
    read off its surviving state.

    ``act_on`` is the door's status precondition, forwarded to :meth:`InteractionStore.enqueue_kill`.
    The default (:data:`KILL_ACT_ON_ANY`) tears down a pending OR an already-resolved park. A
    single-park door passes :data:`KILL_ACT_ON_PENDING`: when the park was answered in the claim
    window, nothing is written, the answer's own continuation owns the run, and this reports
    ``"answered"``.

    When this returns, the named park is revoked, and the settle its prune owes its channel
    completed or left to its own record. Every other park of its run (``walked`` — the ids this walk already reached,
    shared across it — excepted) is revoked with :data:`KILL_ACT_ON_ANY`, and every revoked park
    killed and its terminal delivered; what cannot finish now keeps its kill-due record
    for the reaper and never fails the door.

    ``terminal`` is the door's: :data:`~tai42_contract.interactions.PARK_COMPLETION_WITHDRAWN` for
    a deliberate takedown (nothing is said to the person), the default
    :data:`~tai42_contract.interactions.PARK_COMPLETION_FAILED` for a lapse.

    ``marks_withdrawn`` is the door's too: each pending question the kill ends, a redelivery's among them, keeps a
    withdrawn mark holding ``reason`` until its deadline, so a later act on it is told why it was withdrawn. Without
    it a pruned question is gone.
    """
    walked = set() if walked is None else walked
    walked.add(interaction_id)
    result, due = await _revoke(
        r,
        store,
        interaction_id,
        group_id,
        reason=reason,
        terminal=terminal,
        act_on=act_on,
        marks_withdrawn=marks_withdrawn,
    )
    if due is not None:
        await _finish_kill(r, store, due, walked)
    return result


async def redeliver_kill(store: InteractionStore, due: KillDue) -> bool:
    """A kill-due redelivery: finish the kill again; return whether a live drive turned it away.

    Reads the run's delivery identity, the killed park's continuation tool and the
    door's terminal off the durable kill-due record (the kill already pruned the state), so it
    never re-reads a state hash. The run index is re-read, so a park a
    crashed pass never revoked is revoked now; every record still standing is completed by its own
    redelivery.
    """
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        return await _finish_kill(r, store, due, walked={due.interaction_id}, redelivered=True)


async def kill_members(
    r: Redis,
    store: InteractionStore,
    members: list[str],
    *,
    reason: str,
    terminal: str = PARK_COMPLETION_FAILED,
    walked: set[str] | None = None,
) -> list[str]:
    """Route each of ``members`` through :func:`kill_park` on the shared connection ``r``, de-duplicated.

    The per-member fan-out a subject/thread teardown walk runs, each member delivered the door's
    ``terminal``. ``walked`` is the set of ids the walk already reached (a fresh one when none is
    given), shared with every ``kill_park`` it routes to, so no id is torn down twice — a member of
    a run an earlier member already took down is skipped. Returns the members this call routed
    that named something live (a ``"gone"`` member — already torn down or an orphan index entry —
    and a member an earlier kill of the same walk already tore down are not in the result).
    """
    walked = set() if walked is None else walked
    reached: list[str] = []
    for member in members:
        if member in walked:
            continue
        if await kill_park(r, store, member, None, reason=reason, terminal=terminal, walked=walked) != "gone":
            reached.append(member)
    return reached


async def kill_parks_for_subject(
    kind: str, key: str, *, reason: str, terminal: str = PARK_COMPLETION_FAILED
) -> list[str]:
    """Kill every park / running entry / waiting outcome addressed to ``(kind, key)`` across every scope.

    The subject-erase entry: it walks the subject index for ``(kind, key)`` — reaching parks on
    any scope the subject ever wrote under, not only a single thread index — and routes each member
    through :func:`kill_park` with the door's ``terminal``. A no-op when the interactions store is
    unconfigured. Idempotent, so a delete's own retry re-runs it cleanly. Returns the ids reached.
    """
    if not interactions_store_configured():
        return []
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        return await kill_members(r, store, await store.subject_members(r, kind, key), reason=reason, terminal=terminal)


async def kill_run_if_pending(run_delivery_id: str, *, reason: str, terminal: str = PARK_COMPLETION_FAILED) -> bool:
    """Take the run ``run_delivery_id`` down where a question of it is still pending; return whether it was.

    Each of the run's pending parks is claimed in turn through :func:`kill_park` on the
    :data:`KILL_ACT_ON_PENDING` precondition: one answered in the claim window is passed over, its
    answer's continuation owning it, and the first still pending takes the whole run down with the
    door's ``terminal``, each question it ends marked withdrawn for ``reason``. With no park of it open, a
    run that waits on a chained call alone is taken down by that wait. ``False`` when nothing of the run
    waits, every question was answered before its claim, or the interactions store is unconfigured.
    """
    if not interactions_store_configured():
        return False
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        for member in await store.pending_run_members(r, run_delivery_id):
            result = await kill_park(
                r,
                store,
                member,
                None,
                reason=reason,
                act_on=KILL_ACT_ON_PENDING,
                terminal=terminal,
                marks_withdrawn=True,
            )
            if result == "pruned":
                return True
        if await store.open_run_members(r, run_delivery_id):
            return False
        for member in await store.run_members(r, run_delivery_id):
            if is_chained_park_key(member) and await _waits_on(member):
                result = await kill_park(
                    r, store, member, None, reason=reason, act_on=KILL_ACT_ON_PENDING, terminal=terminal
                )
                if result == "pruned":
                    return True
    return False


async def _waits_on(chain_key: str) -> bool:
    """Whether a run stands parked on the chained call ``chain_key``, its end not come."""
    barrier = await live_barrier(chain_key)
    return barrier is not None and chain_key in barrier.open_members()


async def kill_parked_run(interaction_id: str, *, reason: str, terminal: str = PARK_COMPLETION_FAILED) -> bool:
    """Take down the run parked on ``interaction_id``, a question or a chained call; whether one was.

    ``False`` too when the interactions store is unconfigured.
    """
    if not interactions_store_configured():
        return False
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        return await kill_park(r, store, interaction_id, None, reason=reason, terminal=terminal) != "gone"


async def abort_parked_step(interaction_id: str, *, reason: str) -> bool:
    """End the one step parked on ``interaction_id``, telling every run that waits for it; whether one was.

    A run the step itself waited on ends with it where no other run waits on that one.

    Each park of the step is revoked with a kill-due record that names no terminal, so the step is
    ended and its waiters are told by the kill seam's own completion and redelivery
    (:func:`_finish_kill`). ``False`` too when the interactions store is unconfigured.
    """
    if not interactions_store_configured():
        return False
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        result, due = await _revoke(
            r, store, interaction_id, None, reason=reason, terminal=None, act_on=KILL_ACT_ON_ANY, marks_withdrawn=False
        )
        if due is not None:
            await _finish_kill(r, store, due, {interaction_id})
    return result != "gone"
