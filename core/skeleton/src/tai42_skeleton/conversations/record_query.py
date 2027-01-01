"""The read model over the thread indexes (keyspaces 7-8): thread listings, transcript pages, text searches.

Each read is a page whose cost is the page, never the whole history, and every over-budget scan is
surfaced LOUDLY as truncated.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from functools import partial
from typing import Literal

from redis.asyncio import Redis as AsyncRedis
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.clients.redis_text import redis_text

from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.record_keys import _record_matches, _thread_address_suffix
from tai42_skeleton.conversations.record_pages import (
    MessageSearchPage,
    RouteSearchPosition,
    ThreadPage,
    ThreadSummary,
    TranscriptPage,
)
from tai42_skeleton.conversations.record_store_base import RecordStoreBase
from tai42_skeleton.utils.redis_typing import awaited
from tai42_skeleton.utils.sorted_set_keyset import SortedSetPosition, members_after, walk_members, walk_merged

logger = logging.getLogger(__name__)

#: Newest members of a thread the listing will read for a summary before giving up on it.
#: A thread whose newest members are all rowless is being reclaimed, not displayed.
_THREAD_SUMMARY_SCAN = 20

#: Candidate threads a FILTERED route-thread listing examines before it reports the page
#: LOUDLY truncated. There is no per-route+status index, so a status/address filter is an
#: app-side post-scan and each candidate costs a summary read; this bounds it to a fixed page.
_FILTER_THREAD_SCAN = 500

#: Candidate records a transcript ``q`` search — or a route-scoped message search — examines
#: before it reports the page LOUDLY truncated. Each candidate costs one record read (a full
#: HGETALL + parse, since the searched text lives inside the JSON content blob).
_FILTER_RECORD_SCAN = 1_000

#: Threads or records a filter scan reads in ONE ranged command, so no single reply carries a
#: whole route or thread.
_FILTER_SCAN_WINDOW = 200


class _Passed(Enum):
    """Why a scan leaves a candidate out of its page."""

    NO_MATCH = auto()
    UNREADABLE = auto()


@dataclass(frozen=True)
class _Scan[T]:
    """What a bounded scan found, the last candidate it examined, and which end stopped it."""

    found: list[T]
    examined: int
    unreadable: int
    last: SortedSetPosition | None
    end: Literal["page", "budget", "index"]

    @property
    def truncated(self) -> bool:
        """Whether the budget ended the scan."""
        return self.end == "budget"

    @property
    def next(self) -> SortedSetPosition | None:
        """The place the next page reads after; ``None`` once the index ended."""
        return None if self.end == "index" else self.last


async def _scan[T](
    candidates: AsyncIterator[SortedSetPosition],
    take: Callable[[SortedSetPosition], Awaitable[T | _Passed]],
    *,
    limit: int,
    budget: int,
) -> _Scan[T]:
    """Walk ``candidates`` until ``limit`` of them were taken, ``budget`` were examined, or none is left."""
    found: list[T] = []
    examined = 0
    unreadable = 0
    last: SortedSetPosition | None = None
    async for position in candidates:
        if examined >= budget:
            return _Scan(found, examined, unreadable, last, "budget")
        examined += 1
        last = position
        taken = await take(position)
        if not isinstance(taken, _Passed):
            found.append(taken)
            if len(found) == limit:
                return _Scan(found, examined, unreadable, last, "page")
        elif taken is _Passed.UNREADABLE:
            unreadable += 1
    return _Scan(found, examined, unreadable, last, "index")


class RecordQueryMixin(RecordStoreBase):
    """Thread listings, transcript pages and bounded text searches (keyspaces 7-8)."""

    async def thread_exists(self, route_name: str, thread_id: str) -> bool:
        """Whether ``thread_id`` is a live thread of ``route_name`` — one ZSCORE on the route's thread index.

        The membership check a door takes before entering a thread it did not itself just create.
        """
        async with client_ctx(RedisClient, self.settings.redis) as r:
            score = await awaited(r.zscore(self.settings.keyspace.route_threads_key(route_name), thread_id))
        return score is not None

    async def accepted_after(
        self,
        route_name: str,
        thread_id: str,
        created_at: float,
        *,
        kind: Literal["message", "event"] = "message",
        origin: Literal["client", "operator"] = "client",
    ) -> list[ConversationRecord]:
        """The thread's still-``accepted`` records accepted strictly after ``created_at``, in acceptance order.

        Reads the thread's transcript index (keyspace 7, scored by ``created_at``) for members with a
        greater score, loads each row, and keeps the ones still at ``accepted`` whose ``inbound_kind``
        and ``origin`` match — the participant ``message`` records the overlap decision gathers and the
        pending seam projects, bounded by the thread's FIFO depth (``thread_queue_depth``). The bound
        counts only records that are not send records: the index is read in batches of that depth until
        that many non-send members were read or the index ends, so the sends the thread holds never use
        up the bound. An event turn is excluded by ``kind``; a record that has already left ``accepted``
        (a follower an earlier decision merged or superseded, or one whose turn completed) is not
        returned. A member whose row is gone or unparseable is logged and skipped by the shared loader.
        """
        return [
            record
            async for record in self._followers(route_name, thread_id, created_at)
            if record is not None
            and record.delivery_status is DeliveryStatus.ACCEPTED
            and record.inbound_kind == kind
            and record.origin == origin
        ]

    async def merged_into(self, lead: ConversationRecord) -> list[ConversationRecord]:
        """The followers the overlap decision merged into ``lead``'s turn, in acceptance order.

        Read from the members after ``lead`` under :meth:`accepted_after`'s bound, which bounded the gather that merged
        them: each names ``lead`` as its successor.
        """
        return [
            record
            async for record in self._followers(lead.route_name, lead.thread_id, lead.created_at)
            if record is not None and record.successor_id == lead.message_id
        ]

    async def _followers(
        self, route_name: str, thread_id: str, created_at: float
    ) -> AsyncIterator[ConversationRecord | None]:
        """The thread's members accepted strictly after ``created_at``, oldest first, send records left out.

        At most ``thread_queue_depth`` members, an unreadable one (``None``) counted: the index is read in batches of
        that depth until that many were read or the index ends.
        """
        thread_key = self.settings.keyspace.thread_index_key(route_name, thread_id)
        depth = self.settings.thread_queue_depth
        counted = 0
        async with client_ctx(RedisClient, self.settings.redis) as r:
            async for position in walk_members(r, thread_key, descending=False, window=depth, after=created_at):
                record = await self._load_searched_record(r, position.member)
                if record is not None and record.origin == "send":
                    continue
                counted += 1
                yield record
                if counted == depth:
                    break

    async def latest_thread_record(self, route_name: str, thread_id: str) -> ConversationRecord | None:
        """The newest readable record of a thread, by :meth:`iter_thread_records`; ``None`` when it has none."""
        async for record in self.iter_thread_records([route_name], thread_id):
            return record
        return None

    async def iter_thread_records(
        self, route_names: Sequence[str], thread_id: str
    ) -> AsyncIterator[ConversationRecord]:
        """The readable records of ``thread_id`` across the ``route_names`` indexes, newest first.

        One route is a route-keyed thread; several are a LINKED person's aggregated thread, merged
        across the person's per-route indexes (keyspace 7) by ``(created_at, message_id)`` descending
        — the ``message_id`` tie-break mirrors redis's own equal-score member ordering. Each index
        is read in windows of ``thread_queue_depth``, each window past the last one's end, so the cost
        is what the caller consumes, never the whole history. A member whose row is gone or
        unparseable is logged and skipped by the shared loader. No connection is held while the
        caller consumes a record.
        """
        thread_keys = [self.settings.keyspace.thread_index_key(route_name, thread_id) for route_name in route_names]
        depth = self.settings.thread_queue_depth
        windows: list[list[SortedSetPosition]] = [[] for _ in thread_keys]
        ends: list[SortedSetPosition | None] = [None] * len(thread_keys)
        exhausted = [False] * len(thread_keys)
        while True:
            loaded: list[ConversationRecord] = []
            async with client_ctx(RedisClient, self.settings.redis) as r:
                for index, key in enumerate(thread_keys):
                    if windows[index] or exhausted[index]:
                        continue
                    window = await members_after(r, key, ends[index], depth, descending=True)
                    exhausted[index] = len(window) < depth
                    if window:
                        ends[index] = window[-1]
                    windows[index] = window
                # Merge only while every index that may hold older members has a window to compare.
                while len(loaded) < depth and all(windows[i] or exhausted[i] for i in range(len(thread_keys))):
                    heads = [i for i in range(len(thread_keys)) if windows[i]]
                    if not heads:
                        break
                    newest = max(heads, key=lambda i: (windows[i][0].score, windows[i][0].member))
                    record = await self._load_searched_record(r, windows[newest].pop(0).member)
                    if record is not None:
                        loaded.append(record)
            for record in loaded:
                yield record
            if all(exhausted) and not any(windows):
                return

    async def load_records(self, message_ids: Sequence[str]) -> list[ConversationRecord]:
        """The readable records ``message_ids`` name, in the order given, over one connection.

        A row that is gone or unparseable is logged and skipped by the shared loader.
        """
        async with client_ctx(RedisClient, self.settings.redis) as r:
            loaded = [await self._load_searched_record(r, message_id) for message_id in message_ids]
        return [record for record in loaded if record is not None]

    async def list_route_threads(
        self,
        route_name: str,
        *,
        limit: int,
        after: SortedSetPosition | None = None,
        status: frozenset[DeliveryStatus] | None = None,
        address: str | None = None,
    ) -> tuple[ThreadPage, int]:
        """One page of ``route_name``'s threads past ``after``, newest activity first, with a count of unreadable ones.

        Each thread is summarized from its NEWEST readable record — so the cost is the page, never the
        route's whole history. Reads nothing back into the index: a thread with no readable record left is
        logged, omitted from the page and COUNTED in the returned unreadable total, and the prune pass
        reclaims it — a shorter page is a truthful count, never a silent cut.

        With a ``status`` (the summary ``last_delivery_status`` must be one of the set) or an
        ``address`` (a substring of the thread id's client-address suffix) filter, the read is
        a BOUNDED app-side post-scan — there is no per-route+status index — so ``total`` is
        the number of matches this page found and it may report ``truncated`` (see
        :meth:`_filter_route_threads`).
        """
        key = self.settings.keyspace.route_threads_key(route_name)
        async with client_ctx(RedisClient, self.settings.redis) as r:
            if status is None and address is None:
                total = int(await awaited(r.zcard(key)))
                read = await members_after(r, key, after, limit + 1, descending=True)
                threads: list[ThreadSummary] = []
                unreadable = 0
                for position in read[:limit]:
                    summary = await self._thread_summary(
                        r, route_name, position.member, last_activity_at=position.score
                    )
                    if summary is not None:
                        threads.append(summary)
                    else:
                        unreadable += 1
                following = read[limit - 1] if len(read) > limit else None
                examined = len(read[:limit])
                return ThreadPage(threads=threads, total=total, examined=examined, next=following), unreadable
            return await self._filter_route_threads(
                r, route_name, key, limit=limit, after=after, status=status, address=address
            )

    async def _filter_route_threads(
        self,
        r: AsyncRedis,
        route_name: str,
        key: str,
        *,
        limit: int,
        after: SortedSetPosition | None,
        status: frozenset[DeliveryStatus] | None,
        address: str | None,
    ) -> tuple[ThreadPage, int]:
        """A FILTERED page of a route's threads: a bounded forward scan of the route index past ``after``.

        Post-filters each candidate by the client address in its id (a cheap id test, applied first) and/or
        its summary ``last_delivery_status``. The per-status indexes are GLOBAL and hold ``message_id``s,
        not thread ids, so there is no direct per-route+status serve; this is the correct app-side
        post-filter.

        The scan stops once ``limit`` threads matched, once it examined :data:`_FILTER_THREAD_SCAN`
        candidates (the page is then ``truncated``), or at the index's end. ``next`` is the last candidate
        examined, so the next page passes over none.
        """

        async def take(position: SortedSetPosition) -> ThreadSummary | _Passed:
            if address is not None:
                suffix = _thread_address_suffix(position.member, route_name)
                if suffix is None or address not in suffix:
                    return _Passed.NO_MATCH
            summary = await self._thread_summary(r, route_name, position.member, last_activity_at=position.score)
            if summary is None:
                return _Passed.UNREADABLE
            if status is not None and summary.last_delivery_status not in status:
                return _Passed.NO_MATCH
            return summary

        candidates = walk_members(r, key, descending=True, window=_FILTER_SCAN_WINDOW, after=after)
        scan = await _scan(candidates, take, limit=limit, budget=_FILTER_THREAD_SCAN)
        page = ThreadPage(
            threads=scan.found,
            total=len(scan.found),
            examined=scan.examined,
            truncated=scan.truncated,
            next=scan.next,
        )
        return page, scan.unreadable

    async def _load_searched_record(self, r: AsyncRedis, message_id: str) -> ConversationRecord | None:
        """The record ``message_id`` names, or ``None`` when its row is gone or unparseable.

        A gone or unparseable row is logged LOUDLY and left for the prune pass, never a silent skip. The
        shared read a text search's bounded scan takes for each candidate id.
        """
        hashed = await awaited(r.hgetall(self.settings.keyspace.record_key(message_id)))
        if not hashed:
            logger.warning(
                "conversations: record %r is indexed but has no row; skipped in the search, left for the prune pass",
                message_id,
            )
            return None
        try:
            return self._from_hash(hashed)
        except (ValueError, KeyError):
            logger.warning("conversations: record %r is corrupt and was skipped in the search", message_id)
            return None

    async def list_thread_records(
        self,
        route_name: str,
        thread_id: str,
        *,
        limit: int,
        after: SortedSetPosition | None = None,
        newest_first: bool = False,
        q: str | None = None,
    ) -> tuple[TranscriptPage, int]:
        """One page of a thread's records past ``after`` — oldest first by default, newest first with ``newest_first``.

        Returned with a count of the members it could not read.

        ``newest_first`` is the live-tail order, where the first page always holds the latest messages.
        Either way the page is the next ``limit`` members of the index, which is scored by ``created_at``,
        past the cursor's place, so a record written between two reads moves no later page.

        ``total`` is 0 exactly when the index holds no record for that thread, which is how
        an unknown or fully expired thread is told from an empty page. A member whose row is
        gone or unparseable is logged, skipped and COUNTED in the returned unreadable total; the
        index is left alone — a shorter page is a truthful count, never a silent cut.

        With ``q`` the read is a bounded text search (:meth:`_filtered_records`), and ``total`` is the
        number of matches this page found.
        """
        thread_key = self.settings.keyspace.thread_index_key(route_name, thread_id)
        return await self._merged_records([thread_key], limit=limit, after=after, newest_first=newest_first, q=q)

    async def _merged_records(
        self,
        thread_keys: list[str],
        *,
        limit: int,
        after: SortedSetPosition | None,
        newest_first: bool,
        q: str | None,
        keep: Callable[[ConversationRecord], bool] | None = None,
    ) -> tuple[TranscriptPage, int]:
        """One page past ``after`` of the records of ``thread_keys`` as one order, with a count of the unreadable.

        ``q`` and ``keep`` each filter the records by the bounded scan; with both, a record passes both.
        """
        filters: list[Callable[[ConversationRecord], bool]] = [] if keep is None else [keep]
        if q is not None:
            filters.append(partial(_record_matches, needle=q.lower()))
        merged: list[SortedSetPosition] = []
        async with client_ctx(RedisClient, self.settings.redis) as r:
            total = 0
            for key in thread_keys:
                total += int(await awaited(r.zcard(key)))
            if total == 0:
                return TranscriptPage(records=[], total=0, examined=0), 0
            if filters:
                return await self._filtered_records(
                    r,
                    thread_keys,
                    limit=limit,
                    after=after,
                    newest_first=newest_first,
                    keep=lambda record: all(admits(record) for admits in filters),
                )
            for key in thread_keys:
                merged += await members_after(r, key, after, limit + 1, descending=newest_first)
            merged.sort(key=lambda position: (position.score, position.member), reverse=newest_first)
            return await self._transcript_page(r, merged, limit=limit, total=total)

    async def _transcript_page(
        self, r: AsyncRedis, read: list[SortedSetPosition], *, limit: int, total: int
    ) -> tuple[TranscriptPage, int]:
        """The page of the first ``limit`` places ``read`` names, with a count of those with no readable row.

        A place past the page says another page follows.
        """
        records: list[ConversationRecord] = []
        page = read[:limit]
        for position in page:
            record = await self._load_searched_record(r, position.member)
            if record is not None:
                records.append(record)
        following = page[-1] if len(read) > limit else None
        return TranscriptPage(records=records, total=total, examined=len(page), next=following), len(page) - len(
            records
        )

    async def _filtered_records(
        self,
        r: AsyncRedis,
        thread_keys: list[str],
        *,
        limit: int,
        after: SortedSetPosition | None,
        newest_first: bool,
        keep: Callable[[ConversationRecord], bool],
    ) -> tuple[TranscriptPage, int]:
        """One page of the records ``keep`` admits over ``thread_keys`` merged into one order.

        Returned with a count of the unreadable members met.

        Each candidate costs a full row read (what ``keep`` reads lives inside the JSON blob), so the scan
        stops once ``limit`` records matched, once it examined :data:`_FILTER_RECORD_SCAN` candidates (the
        page is then ``truncated``), or at the end of every index. ``next`` is the last candidate examined,
        so the next page passes over none.
        """
        candidates = walk_merged(r, thread_keys, descending=newest_first, window=_FILTER_SCAN_WINDOW, after=after)
        scan = await self._scan_records(r, candidates, keep, limit=limit, budget=_FILTER_RECORD_SCAN)
        page = TranscriptPage(
            records=scan.found,
            total=len(scan.found),
            examined=scan.examined,
            truncated=scan.truncated,
            next=scan.next,
        )
        return page, scan.unreadable

    async def _scan_records(
        self,
        r: AsyncRedis,
        candidates: AsyncIterator[SortedSetPosition],
        keep: Callable[[ConversationRecord], bool],
        *,
        limit: int,
        budget: int,
    ) -> _Scan[ConversationRecord]:
        """The bounded scan of the records ``candidates`` name for those ``keep`` admits."""

        async def take(position: SortedSetPosition) -> ConversationRecord | _Passed:
            record = await self._load_searched_record(r, position.member)
            if record is None:
                return _Passed.UNREADABLE
            return record if keep(record) else _Passed.NO_MATCH

        return await _scan(candidates, take, limit=limit, budget=budget)

    async def list_person_thread_records(
        self,
        route_names: list[str],
        thread_id: str,
        *,
        limit: int,
        after: SortedSetPosition | None = None,
        newest_first: bool = False,
        q: str | None = None,
        keep: Callable[[ConversationRecord], bool] | None = None,
    ) -> tuple[TranscriptPage, int]:
        """One page of a LINKED person's aggregated transcript past ``after``: a k-way merge over N per-route indexes.

        Returned with a count of the members it could not read.

        Merges the same ``thread_id`` (``bridge:@person:{id}``) across the person's N per-route indexes, so
        one full history is served and never a partial slice.

        ``total`` is ``Σ zcard`` over the N indexes. For a page, the next ``limit + 1`` members past the
        cursor's place are read from EACH index in the requested order (the page can draw at most that
        many from any one index), merged and sorted by ``(created_at, message_id)`` in that same
        direction — the ``message_id`` tie-break mirrors redis's own equal-score member ordering, so
        cross-index ties page deterministically — and cut to ``limit``. A member whose row is gone or
        unparseable is logged, skipped and COUNTED in the returned unreadable total.

        ``q`` keeps the records whose text matches it and ``keep`` those it admits. With either the read is
        a bounded scan (:meth:`_filtered_records`), and ``total`` is the number of matches this page found.
        """
        thread_keys = [self.settings.keyspace.thread_index_key(route_name, thread_id) for route_name in route_names]
        return await self._merged_records(
            thread_keys, limit=limit, after=after, newest_first=newest_first, q=q, keep=keep
        )

    async def search_route_messages(
        self, route_name: str, *, limit: int, after: RouteSearchPosition | None = None, q: str
    ) -> tuple[MessageSearchPage, int]:
        """One page of the records on ``route_name`` whose text matches ``q``, across ALL the route's threads.

        A BOUNDED nested scan past ``after`` (the route's threads newest-active first, then each thread's
        records newest first), since there is no per-route record index. It stops once ``limit`` records
        matched, once a budget is spent (the page is then ``truncated``), or at the route's end. The scan is
        bounded in BOTH dimensions: at most :data:`_FILTER_THREAD_SCAN` threads visited and
        :data:`_FILTER_RECORD_SCAN` records read. Bounding threads too is load-bearing: a route of many
        stranded members whose per-thread index is momentarily empty would otherwise let the thread loop run
        unbounded without ever spending a record. ``examined`` counts the records, ``total`` this page's
        matches; ``next`` is the last place examined, so the next page passes over none. A member whose row
        is gone or unparseable is logged LOUDLY, skipped and COUNTED in the returned unreadable total, never
        a silent cut.
        """
        matches = partial(_record_matches, needle=q.lower())
        found: list[ConversationRecord] = []
        examined = unreadable = visited = 0
        truncated = False
        place: RouteSearchPosition | None = None
        async with client_ctx(RedisClient, self.settings.redis) as r:
            async for thread, behind in self._searched_threads(r, route_name, after):
                if visited >= _FILTER_THREAD_SCAN:
                    truncated = True
                    break
                visited += 1
                records = walk_members(
                    r,
                    self.settings.keyspace.thread_index_key(route_name, thread.member),
                    descending=True,
                    window=_FILTER_SCAN_WINDOW,
                    after=behind,
                )
                scan = await self._scan_records(
                    r, records, matches, limit=limit - len(found), budget=_FILTER_RECORD_SCAN - examined
                )
                found += scan.found
                examined += scan.examined
                unreadable += scan.unreadable
                if scan.end == "index":
                    place = RouteSearchPosition(thread=thread, record=None)
                    continue
                if scan.last is not None:
                    place = RouteSearchPosition(thread=thread, record=scan.last)
                truncated = scan.truncated
                break
            else:
                place = None
        page = MessageSearchPage(records=found, total=len(found), examined=examined, truncated=truncated, next=place)
        return page, unreadable

    async def _searched_threads(
        self, r: AsyncRedis, route_name: str, after: RouteSearchPosition | None
    ) -> AsyncIterator[tuple[SortedSetPosition, SortedSetPosition | None]]:
        """The route's threads a search past ``after`` reads, each with the record its read goes on after.

        The thread ``after`` stopped in comes first, by its id, so its older records are read wherever new activity
        has moved it in the route's index; the others follow, newest-active first.
        """
        if after is not None and after.record is not None:
            yield after.thread, after.record
        route_key = self.settings.keyspace.route_threads_key(route_name)
        async for thread in walk_members(
            r,
            route_key,
            descending=True,
            window=_FILTER_SCAN_WINDOW,
            after=None if after is None else after.thread,
        ):
            yield thread, None

    async def _thread_summary(
        self, r: AsyncRedis, route_name: str, thread_id: str, *, last_activity_at: float
    ) -> ThreadSummary | None:
        """Summarize ``thread_id`` from the newest readable record among its newest members, or ``None``.

        Scans its :data:`_THREAD_SUMMARY_SCAN` newest members and returns ``None`` when none is readable.

        ``last_activity_at`` is the route index's own score — the value the listing SORTS
        by — passed in so the row shown and the order it is shown in can never disagree.
        Reads nothing back into the index.
        """
        thread_key = self.settings.keyspace.thread_index_key(route_name, thread_id)
        for member in await awaited(r.zrevrange(thread_key, 0, _THREAD_SUMMARY_SCAN - 1)):
            message_id = redis_text(member)
            hashed = await awaited(r.hgetall(self.settings.keyspace.record_key(message_id)))
            if not hashed:
                continue
            try:
                record = self._from_hash(hashed)
            except (ValueError, KeyError):
                # Keep scanning: one unreadable record must not hide a live thread from the
                # operator listing forever — its OTHER records are readable, and the prune
                # never reclaims a thread whose rows exist.
                logger.warning(
                    "conversations: record %r is corrupt and was skipped in thread %r's summary scan",
                    message_id,
                    thread_id,
                )
                continue
            return ThreadSummary(
                thread_id=thread_id,
                client_address=record.client_address,
                last_activity_at=last_activity_at,
                message_count=int(await awaited(r.zcard(thread_key))),
                last_delivery_status=record.delivery_status,
            )
        logger.warning(
            "conversations: thread %r on route %r has no readable record among its %d newest members; "
            "omitted from the listing, left for the prune pass",
            thread_id,
            route_name,
            _THREAD_SUMMARY_SCAN,
        )
        return None
