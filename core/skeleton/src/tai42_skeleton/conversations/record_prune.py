"""The retention prune: the only place either thread index shrinks outside a record delete.

Plus the route/thread teardown a route or thread delete runs and the resumable cursor a pass
returns.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from redis.asyncio import Redis as AsyncRedis
from tai42_contract.conversations import ConversationRoute
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.clients.redis_text import redis_text

from tai42_skeleton.conversations.models import TERMINAL_STATUSES
from tai42_skeleton.conversations.person_thread import person_routes
from tai42_skeleton.conversations.record_keys import _resume_at
from tai42_skeleton.conversations.record_scripts import (
    _DELETE_LUA,
    _DROP_ROUTE_THREADS_LUA,
    _INDEXED_STATUSES,
    _PRUNE_THREAD_LUA,
    _ROUTE_STANDS,
)
from tai42_skeleton.conversations.record_send_scripts import (
    _FORGET_SENDING_LUA,
)
from tai42_skeleton.conversations.record_store_base import RecordStoreBase
from tai42_skeleton.conversations.route_settings import route_settings
from tai42_skeleton.conversations.thread_ids import person_id_of
from tai42_skeleton.utils.redis_typing import awaited, eval_script

if TYPE_CHECKING:
    from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager

logger = logging.getLogger(__name__)

#: Members of one thread's index, and threads of one route's index, a prune pass reads in
#: ONE command. Both bound a single reply, so no pass ever asks Redis for a whole index.
_PRUNE_MEMBERS_PER_BATCH = 200
_PRUNE_THREADS_PER_BATCH = 200

#: Units of work one prune pass spends. A thread costs one unit to EXAMINE plus one per
#: candidate member it offers, so a route of a hundred thousand HEALTHY threads is bounded
#: too; what is left over drains on the passes that follow.
_PRUNE_WORK_PER_PASS = 5_000


async def _written_elsewhere(manager: BaseConversationsManager, route_name: str, thread_id: str) -> bool:
    """Whether ``thread_id`` is a person's thread they write in on a standing route other than ``route_name``.

    Read off the person's present addresses, never the thread indexes: a route the person has no record on
    yet counts, and a name whose route is gone does not.
    """
    person_id = person_id_of(thread_id)
    if person_id is None:
        return False
    person = await manager.persons.get_by_id(person_id)
    if person is None:
        return False
    for other in sorted(person_routes(person) - {route_name}):
        if await manager.get_route(other) is not None:
            return True
    return False


@dataclass(frozen=True)
class PruneCursor:
    """Where a prune pass stopped, so the next one RESUMES there.

    Resuming avoids re-reading the same head of the same index forever.

    A record carries no expiry until it turns terminal, so an index member can be older
    than the retention window while its row is still very much alive. A run of such members
    at the front of a thread — or a run of such threads at the front of a route — would
    absorb every pass's budget and the reclaimable members behind them would never be
    reached. The cursor is what turns that live-lock into forward progress.

    ``route_name`` is the route the pass stopped in, ``thread_rank`` the rank it stopped at
    in that route's thread index, and ``member_rank`` the rank it stopped at inside that
    thread's own index. A cursor naming a route that no longer exists simply starts the
    next pass from the beginning.

    ``thread_id`` pins ``member_rank`` to the thread it was measured in. A thread that
    leaves the route index between two passes shifts every thread behind it down one rank,
    so the rank alone would carry a member offset into a DIFFERENT thread and silently skip
    that thread's first members; the next pass applies ``member_rank`` only when the thread
    standing at ``thread_rank`` is still this one.
    """

    route_name: str | None = None
    thread_rank: int = 0
    member_rank: int = 0
    thread_id: str | None = None


#: The cursor a pass starts (and wraps) at: the first thread of the first route.
PRUNE_START = PruneCursor()


@dataclass(frozen=True)
class _ThreadPruneStep:
    """What draining one thread cost and where it left off.

    ``resume_rank`` is ``None`` exactly when the thread has no expired candidate left to offer;
    ``emptied`` says the thread's index ran empty, which took it out of the route index and
    shifted the ranks of every thread behind it down by one.
    """

    spent: int
    resume_rank: int | None
    emptied: bool


class RecordPruneMixin(RecordStoreBase):
    """Reclamation and teardown of the thread/route indexes (keyspaces 7-8)."""

    async def prune_expired_terminal_indexes(
        self, routes: Mapping[str, ConversationRoute], cursor: PruneCursor = PRUNE_START
    ) -> PruneCursor:
        """Drop the index members no read reaches, so neither index outgrows the keyspace it names.

        The retained keyspace stays bounded: the ONLY place either thread index shrinks outside
        a record delete — the reads deliberately leave it alone.

        Terminal-status members are dropped by score: a member's score is its row's exact
        expiry moment, and the ``delivered``/``shed``/``silent`` indexes are read by nothing
        (the live and on-demand ones are pruned lazily on every read).

        Every thread of every route of ``routes`` (by name) is then offered its expired members — a
        member scored older than its route's retention window whose row is indeed gone — so a long-lived
        ACTIVE thread stops over-reporting its ``message_count`` too, not just an idle one.

        One pass is BOUNDED in every dimension: it reads at most
        :data:`_PRUNE_THREADS_PER_BATCH` threads and :data:`_PRUNE_MEMBERS_PER_BATCH`
        members per command, and spends at most :data:`_PRUNE_WORK_PER_PASS` units of work,
        one per thread EXAMINED plus one per candidate member offered. A route holding a
        hundred thousand healthy threads therefore costs a fixed pass, not a hundred
        thousand round trips.

        Takes the cursor the previous pass returned and returns where this one stopped, so
        the work left over is picked up from there rather than re-read from the front (see
        :class:`PruneCursor`). A pass that walked every route returns
        :data:`PRUNE_START`.
        """
        now = time.time()
        budget = _PRUNE_WORK_PER_PASS
        names = _resume_at(list(routes), cursor.route_name)
        async with client_ctx(RedisClient, self.settings.redis) as r:
            for status in TERMINAL_STATUSES:
                await awaited(r.zremrangebyscore(self.settings.keyspace.status_index_key(status.value), "-inf", now))
            for position, route_name in enumerate(names):
                retention = route_settings(routes[route_name], self.settings).answer_retention_ttl_seconds
                resuming = position == 0 and route_name == cursor.route_name
                spent, stopped = await self._prune_route(
                    r,
                    route_name,
                    now - retention,
                    thread_rank=cursor.thread_rank if resuming else 0,
                    member_rank=cursor.member_rank if resuming else 0,
                    member_thread=cursor.thread_id if resuming else None,
                    budget=budget,
                )
                budget -= spent
                if stopped is not None:
                    return stopped
                if budget <= 0:
                    following = names[position + 1 :]
                    return PruneCursor(following[0]) if following else PRUNE_START
        return PRUNE_START

    async def _prune_route(
        self,
        r: AsyncRedis,
        route_name: str,
        expired_before: float,
        *,
        thread_rank: int,
        member_rank: int,
        member_thread: str | None,
        budget: int,
    ) -> tuple[int, PruneCursor | None]:
        """Walk one route's threads from ``thread_rank`` on, spending at most ``budget`` units of work.

        Walks in rank windows of :data:`_PRUNE_THREADS_PER_BATCH`.

        Returns ``(spent, stopped)``, where ``stopped`` is the cursor to resume from when
        the budget ran out mid-route and ``None`` when the route was walked to its end. A
        thread that empties leaves the route index and shifts the threads behind it down one
        rank, so the walking rank advances only over the threads that SURVIVED — the next
        window can then neither skip a thread nor re-read one.

        ``member_rank`` is applied only to ``member_thread``: between two passes a thread at
        a LOWER rank can vanish and shift this one out from under the rank the last pass
        recorded, and a member offset carried into a different thread would silently skip
        that thread's first members.
        """
        key = self.settings.keyspace.route_threads_key(route_name)
        spent = 0
        rank = thread_rank
        resume_member = member_rank
        resume_thread = member_thread
        while spent < budget:
            members = await awaited(r.zrange(key, rank, rank + _PRUNE_THREADS_PER_BATCH - 1))
            if not members:
                return spent, None
            for member in members:
                thread_id = redis_text(member)
                if thread_id != resume_thread:
                    # Not the thread the member offset was measured in: start it from rank 0.
                    resume_member, resume_thread = 0, thread_id
                if spent >= budget:
                    return spent, PruneCursor(route_name, rank, resume_member, resume_thread)
                step = await self._prune_thread(
                    r,
                    route_name,
                    thread_id,
                    expired_before,
                    start_rank=resume_member,
                    budget=budget - spent - 1,
                )
                # One unit for EXAMINING the thread, so a route of healthy threads — each
                # costing one ranged read and buying no member work — is bounded too.
                spent += 1 + step.spent
                resume_member, resume_thread = 0, None
                if step.resume_rank is not None:
                    return spent, PruneCursor(route_name, rank, step.resume_rank, thread_id)
                if not step.emptied:
                    rank += 1
        return spent, PruneCursor(route_name, rank, 0)

    async def _prune_thread(
        self,
        r: AsyncRedis,
        route_name: str,
        thread_id: str,
        expired_before: float,
        *,
        start_rank: int,
        budget: int,
    ) -> _ThreadPruneStep:
        """Offer one thread's retention-expired candidates to the atomic prune step, from ``start_rank`` on.

        Offered one bounded batch at a time until the thread has none left or ``budget`` units
        of work are spent.

        A candidate whose row is still there is NOT removed, so the rank of the next
        unexamined member is the rank walked to minus the members the step did remove.

        The first batch always runs, so a thread reached with no budget left still costs one
        ranged read: the pass may overshoot by one batch per thread rather than charge for
        work it did not do.

        A thread with NO candidate is still offered to the step, so one whose index has run
        empty leaves the route index here. Nothing else would ever drop it: the reads
        deliberately leave the index alone, and a thread that can offer no member would
        otherwise be examined and skipped by every pass forever, over-counting the route's
        ``total``, re-logging the read doors' orphan warning and blocking a door edit behind
        a count with no visible thread.
        """
        thread_key = self.settings.keyspace.thread_index_key(route_name, thread_id)
        route_key = self.settings.keyspace.route_threads_key(route_name)
        spent = 0
        rank = start_rank
        while True:
            candidates = [
                redis_text(member)
                for member in await awaited(
                    r.zrangebyscore(thread_key, "-inf", expired_before, start=rank, num=_PRUNE_MEMBERS_PER_BATCH)
                )
            ]
            if not candidates:
                _, remaining = await eval_script(r, _PRUNE_THREAD_LUA, 2, thread_key, route_key, thread_id)
                return _ThreadPruneStep(spent, None, emptied=int(remaining) == 0)
            keys = [thread_key, route_key]
            keys.extend(self.settings.keyspace.record_key(message_id) for message_id in candidates)
            removed, remaining = await eval_script(r, _PRUNE_THREAD_LUA, len(keys), *keys, thread_id, *candidates)
            spent += len(candidates)
            rank += len(candidates) - int(removed)
            if int(remaining) == 0:
                return _ThreadPruneStep(spent, None, emptied=True)
            if len(candidates) < _PRUNE_MEMBERS_PER_BATCH:
                return _ThreadPruneStep(spent, None, emptied=False)
            if spent >= budget:
                return _ThreadPruneStep(spent, rank, emptied=False)

    async def count_route_threads(self, route_name: str) -> int:
        """How many threads ``route_name``'s index holds.

        The count the delete door reads to tell an unknown route from one whose reclamation was
        interrupted and is owed.
        """
        async with client_ctx(RedisClient, self.settings.redis) as r:
            return int(await awaited(r.zcard(self.settings.keyspace.route_threads_key(route_name))))

    async def route_thread_ids(self, route_name: str) -> list[str]:
        """Every thread id currently in ``route_name``'s thread index.

        The route delete's work list for a per-thread cascade (parked-ask cancellation) that
        must run BEFORE :meth:`drop_route_threads` tears the indexes down. A plain read that
        reclaims nothing; the index itself is walked and dropped by ``drop_route_threads``. Read
        in full because the cascade must reach every thread the route owns, not a page of them.
        """
        async with client_ctx(RedisClient, self.settings.redis) as r:
            key = self.settings.keyspace.route_threads_key(route_name)
            return [redis_text(member) for member in await awaited(r.zrange(key, 0, -1))]

    async def drop_route_threads(self, route_name: str) -> None:
        """Delete a route's thread indexes, only while no row stands under its name.

        Every per-thread transcript ZSET the route's thread index names, and the mode override and
        stated language of each thread not written in on another standing route
        (:func:`_written_elsewhere`); the index itself goes with its last member, as Redis removes an
        emptied sorted set. Neither the transcript indexes nor the route index carry a TTL and the prune
        pass only walks LIVE routes, so a deleted route's indexes are unreachable unless its delete
        reclaims them here. The records themselves are left to their own retention TTL, and each thread's
        record of its memories is left with them, for the erase or the thread delete that ends the
        thread.

        Whether a row stands is decided in the same step as each window's deletes, so a route
        written under the name meanwhile keeps the threads opened on it, and the walk ends there.

        Walked in rank windows of :data:`_PRUNE_THREADS_PER_BATCH`, so no single reply
        carries a whole route's threads; each window leaves the route index as it is
        handled, which is what makes re-reading rank 0 walk forward, and what makes an
        interrupted run RESUMABLE: a thread's own index is deleted in the same step as the
        thread leaves the route index, so the route index still names every thread a stopped run had not
        finished with, and re-running this reclaims exactly the remainder. That index is
        therefore the durable marker a repeated delete finds the work by — which is why the
        delete door treats a name with a surviving route index as reclaimable rather than
        as an unknown route.
        """
        keyspace = self.settings.keyspace
        threads_key = keyspace.route_threads_key(route_name)
        async with client_ctx(RedisClient, self.settings.redis) as r:
            while True:
                window = [
                    redis_text(member)
                    for member in await awaited(r.zrange(threads_key, 0, _PRUNE_THREADS_PER_BATCH - 1))
                ]
                if not window:
                    return
                keys = [keyspace.route_key(route_name), threads_key]
                for thread_id in window:
                    keys.append(keyspace.thread_index_key(route_name, thread_id))
                    if not await _written_elsewhere(self.manager, route_name, thread_id):
                        keys += [keyspace.mode_key(thread_id), keyspace.thread_locale_key(thread_id)]
                dropped = int(await eval_script(r, _DROP_ROUTE_THREADS_LUA, len(keys), *keys, *window))
                if dropped == _ROUTE_STANDS:
                    return

    async def forget_sending(self, route_name: str, thread_id: str) -> int:
        """Mark every send of ``route_name`` still going out as landing nowhere in ``thread_id``.

        Each ``sending`` row of the route's in-flight set gets the thread named in its
        ``forgotten_threads``, so its placement step deletes it when it lands there; a member
        that already ended leaves the set. Removes no row. Returns how many rows it marked.
        """
        inflight = self.settings.keyspace.route_sending_key(route_name)
        marked = 0
        async with client_ctx(RedisClient, self.settings.redis) as r:
            for member in await awaited(r.smembers(inflight)):
                message_id = redis_text(member)
                marked += int(
                    await eval_script(
                        r,
                        _FORGET_SENDING_LUA,
                        2,
                        inflight,
                        self.settings.keyspace.record_key(message_id),
                        message_id,
                        thread_id,
                    )
                )
        return marked

    async def add_thread_memory(self, thread_id: str, provider: str, checkpoint_thread_id: str) -> None:
        """Record that ``thread_id``'s turns are kept in ``checkpoint_thread_id`` on ``provider``; idempotent."""
        member = json.dumps([provider, checkpoint_thread_id], separators=(",", ":"))
        async with client_ctx(RedisClient, self.settings.redis) as r:
            await awaited(r.sadd(self.settings.keyspace.thread_memories_key(thread_id), member))

    async def thread_memories(self, thread_id: str) -> list[tuple[str, str]]:
        """Each ``(provider, checkpoint_thread_id)`` ``thread_id``'s turns were kept in, sorted."""
        async with client_ctx(RedisClient, self.settings.redis) as r:
            members = await awaited(r.smembers(self.settings.keyspace.thread_memories_key(thread_id)))
        memories: list[tuple[str, str]] = []
        for member in members:
            provider, checkpoint_thread_id = json.loads(redis_text(member))
            memories.append((provider, checkpoint_thread_id))
        return sorted(memories)

    async def drop_thread(self, route_name: str, thread_id: str) -> int:
        """Delete one thread under ``route_name`` outright.

        Removes every answer record its transcript index names, that index, the thread's
        membership in the route index, its mode override, its stated language and its record of the memories
        its turns were kept in, which the caller deletes first. Returns the number of record ROWS removed
        (an index member whose row already expired counts 0 yet is still unindexed).

        RETRYABLE: draining the transcript index reclaims the route member with the last
        record (the same atomic step a record delete takes), so an interrupted run leaves the
        still-indexed remainder for a re-run, and the trailing deletes cover an index already
        emptied and a route member stranded without one. Neither thread index carries a TTL and
        the prune pass walks LIVE routes only, so nothing here may leave a member behind: the
        operator asked for the thread gone now, not on the records' own retention clock.

        A forgotten record's message refs, keyspace-3 entries and ask entry go with it. A send
        still going out on the route is reached FIRST, through the route's in-flight set
        (:meth:`forget_sending`): it is forgotten when it ends, not by this call — its completion,
        end or settle deletes it when the thread it lands in is this one, so until then (at most
        one settle deadline) its row, in ``sending`` and in no thread index, still holds the
        participant's address, and ``removed`` does not count it. A send whose outcome lands in a
        thread that was not forgotten is recorded there.
        """
        await self.forget_sending(route_name, thread_id)
        thread_key = self.settings.keyspace.thread_index_key(route_name, thread_id)
        route_key = self.settings.keyspace.route_threads_key(route_name)
        status_keys = [self.settings.keyspace.status_index_key(status.value) for status in _INDEXED_STATUSES]
        flag_prefixes = self.settings.keyspace.receipt_flag_prefixes()
        removed = 0
        async with client_ctx(RedisClient, self.settings.redis) as r:
            while True:
                members = [
                    redis_text(member)
                    for member in await awaited(r.zrange(thread_key, 0, _PRUNE_MEMBERS_PER_BATCH - 1))
                ]
                if not members:
                    break
                for message_id in members:
                    keys = [self.settings.keyspace.record_key(message_id), *status_keys, thread_key, route_key]
                    removed += int(
                        await eval_script(r, _DELETE_LUA, len(keys), *keys, message_id, thread_id, flag_prefixes)
                    )
            await awaited(r.delete(thread_key))
            await awaited(r.zrem(route_key, thread_id))
            await awaited(
                r.delete(
                    self.settings.keyspace.mode_key(thread_id), self.settings.keyspace.thread_locale_key(thread_id)
                )
            )
            await awaited(r.delete(self.settings.keyspace.thread_memories_key(thread_id)))
        return removed
