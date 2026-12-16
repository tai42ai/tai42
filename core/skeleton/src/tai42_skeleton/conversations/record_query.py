"""The read model over the thread indexes (keyspaces 7-8): thread listings, transcript pages, text searches.

Each read is a page whose cost is the page, never the whole history, and every over-budget scan is
surfaced LOUDLY as truncated.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from typing import Literal

from redis.asyncio import Redis as AsyncRedis
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.utils.keyset_paging import page_past

from tai42_skeleton.conversations import records as _records
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.record_keys import _member, _record_matches, _thread_address_suffix
from tai42_skeleton.conversations.record_pages import (
    MessageSearchPage,
    RouteSearchPosition,
    ThreadPage,
    ThreadSummary,
    TranscriptPage,
)
from tai42_skeleton.conversations.record_store_base import RecordStoreBase
from tai42_skeleton.utils.redis_typing import awaited
from tai42_skeleton.utils.sorted_set_keyset import SortedSetPosition, members_after, past_position, walk_members

logger = logging.getLogger(__name__)


def _thread_position(summary: ThreadSummary) -> SortedSetPosition:
    """A listed thread's place in its route's activity index."""
    return SortedSetPosition(score=summary.last_activity_at, member=summary.thread_id)


class RecordQueryMixin(RecordStoreBase):
    """Thread listings, transcript pages and bounded text searches (keyspaces 7-8)."""

    async def thread_exists(self, route_name: str, thread_id: str) -> bool:
        """Whether ``thread_id`` is a live thread of ``route_name`` — one ZSCORE on the route's thread index.

        The membership check a door takes before entering a thread it did not itself just create.
        """
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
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
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            async for position in walk_members(r, thread_key, descending=False, window=depth, after=created_at):
                record = await self._load_searched_record(r, position.member)
                if record is not None and record.origin == "send":
                    continue
                counted += 1
                yield record
                if counted == depth:
                    break

    async def latest_thread_record(
        self, route_name: str, thread_id: str, *, skip_sends: bool
    ) -> ConversationRecord | None:
        """The newest readable record of a thread, read through :meth:`iter_thread_records`.

        With ``skip_sends`` it is the newest record that is not a send record (``origin`` ``"send"``).
        ``None`` when the thread has no such readable record.
        """
        async for record in self.iter_thread_records([route_name], thread_id):
            if not (skip_sends and record.origin == "send"):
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
            async with _records.client_ctx(RedisClient, self.settings.redis) as r:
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
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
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
        the number of matches the scan found and it may report ``truncated`` (see
        :meth:`_filter_route_threads`).
        """
        key = self.settings.keyspace.route_threads_key(route_name)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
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
                return ThreadPage(threads=threads, total=total, next=following), unreadable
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
        """A FILTERED page of a route's threads: a bounded forward scan of the route index, newest activity first.

        Post-filters each candidate by the client address in its id (a cheap id test, applied first) and/or
        its summary ``last_delivery_status``. The per-status indexes are GLOBAL and hold ``message_id``s,
        not thread ids, so there is no direct per-route+status serve; this is the correct app-side
        post-filter.

        The scan spends at most :data:`_FILTER_THREAD_SCAN` candidates, read in windows of
        :data:`_FILTER_SCAN_WINDOW`. If it spends that budget before the index is exhausted it
        reports ``truncated`` — the page (and ``total``) is then a bounded view and matches may
        lie beyond it. ``total`` is the number of matches found; the page is the first ``limit`` of them
        past ``after``.
        """
        matched: list[ThreadSummary] = []
        examined = 0
        truncated = False
        unreadable = 0
        async for position in walk_members(r, key, descending=True, window=_records._FILTER_SCAN_WINDOW):
            if examined >= _records._FILTER_THREAD_SCAN:
                truncated = True
                break
            examined += 1
            thread_id = position.member
            if address is not None:
                suffix = _thread_address_suffix(thread_id, route_name)
                if suffix is None or address not in suffix:
                    continue
            summary = await self._thread_summary(r, route_name, thread_id, last_activity_at=position.score)
            if summary is None:
                unreadable += 1
                continue
            if status is not None and summary.last_delivery_status not in status:
                continue
            matched.append(summary)
        threads, following = page_past(
            [(_thread_position(summary), summary) for summary in matched], limit, past_position(after, descending=True)
        )
        return ThreadPage(threads=threads, total=len(matched), truncated=truncated, next=following), unreadable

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

        With ``q`` the read is a BOUNDED text search over the record content: each candidate
        costs a full row read (the searched text lives inside the JSON blob), so the scan
        spends at most :data:`_FILTER_RECORD_SCAN` candidates and reports ``truncated`` if it
        runs out of budget before the index is exhausted. ``total`` is then the number of
        matches found and the page is the first ``limit`` of them past ``after``; a thread with
        no match reads as an empty page, told from an unknown thread by the empty-index short
        circuit above.
        """
        thread_key = self.settings.keyspace.thread_index_key(route_name, thread_id)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            total = int(await awaited(r.zcard(thread_key)))
            if total == 0:
                return TranscriptPage(records=[], total=0), 0
            if q is not None:
                matched, truncated, unreadable = await self._search_thread(
                    r, thread_key, newest_first=newest_first, needle=q.lower()
                )
                records, following = page_past(matched, limit, past_position(after, descending=newest_first))
                return TranscriptPage(
                    records=records, total=len(matched), truncated=truncated, next=following
                ), unreadable
            read = await members_after(r, thread_key, after, limit + 1, descending=newest_first)
            records, unreadable = await self._load_records(r, read[:limit])
        return TranscriptPage(
            records=records, total=total, next=read[limit - 1] if len(read) > limit else None
        ), unreadable

    async def _load_records(
        self, r: AsyncRedis, positions: list[SortedSetPosition]
    ) -> tuple[list[ConversationRecord], int]:
        """The records the index places name, in order, and how many of them had no readable row."""
        records: list[ConversationRecord] = []
        unreadable = 0
        for position in positions:
            record = await self._load_searched_record(r, position.member)
            if record is not None:
                records.append(record)
            else:
                unreadable += 1
        return records, unreadable

    async def _search_thread(
        self, r: AsyncRedis, thread_key: str, *, newest_first: bool, needle: str
    ) -> tuple[list[tuple[SortedSetPosition, ConversationRecord]], bool, int]:
        """The records of one thread index matching ``needle``, walked in the requested order in bounded windows.

        Spends at most :data:`_FILTER_RECORD_SCAN` candidate reads. Returns ``(matches, truncated, unreadable)`` —
        each match with its place in the index, ``truncated`` True when the budget ran out before the index was
        exhausted, ``unreadable`` the count of scanned members whose row was gone or unparseable.
        """
        matched: list[tuple[SortedSetPosition, ConversationRecord]] = []
        examined = 0
        unreadable = 0
        async for position in walk_members(r, thread_key, descending=newest_first, window=_records._FILTER_SCAN_WINDOW):
            if examined >= _records._FILTER_RECORD_SCAN:
                return matched, True, unreadable
            examined += 1
            record = await self._load_searched_record(r, position.member)
            if record is None:
                unreadable += 1
                continue
            if _record_matches(record, needle):
                matched.append((position, record))
        return matched, False, unreadable

    async def list_person_thread_records(
        self,
        route_names: list[str],
        thread_id: str,
        *,
        limit: int,
        after: SortedSetPosition | None = None,
        newest_first: bool = False,
        q: str | None = None,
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

        With ``q`` the read is a BOUNDED text search: at most :data:`_FILTER_RECORD_SCAN` members are
        fetched from EACH index (an index that fills that window may hold more, so the search reports
        ``truncated``), merged in the requested order, then read and matched up to the same candidate
        budget. ``total`` is then the number of matches found and the page is the first ``limit`` of them
        past ``after``.
        """
        thread_keys = [self.settings.keyspace.thread_index_key(route_name, thread_id) for route_name in route_names]
        merged: list[SortedSetPosition] = []
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            total = 0
            for key in thread_keys:
                total += int(await awaited(r.zcard(key)))
            if total == 0:
                return TranscriptPage(records=[], total=0), 0
            if q is not None:
                return await self._search_person_thread(
                    r, thread_keys, limit=limit, after=after, newest_first=newest_first, needle=q.lower()
                )
            for key in thread_keys:
                merged += await members_after(r, key, after, limit + 1, descending=newest_first)
            merged.sort(key=lambda position: (position.score, position.member), reverse=newest_first)
            records, unreadable = await self._load_records(r, merged[:limit])
        following = merged[limit - 1] if len(merged) > limit else None
        return TranscriptPage(records=records, total=total, next=following), unreadable

    async def _search_person_thread(
        self,
        r: AsyncRedis,
        thread_keys: list[str],
        *,
        limit: int,
        after: SortedSetPosition | None,
        newest_first: bool,
        needle: str,
    ) -> tuple[TranscriptPage, int]:
        """The bounded text search over a person's aggregated transcript, with a count of unreadable ones.

        At most :data:`_FILTER_RECORD_SCAN` members from each index (a filled window means the index may
        hold more), merged in the requested order, read and matched up to the same budget. ``truncated``
        if any index filled its window or the match scan spent its budget. A member whose row is gone or
        unparseable is logged, skipped and COUNTED in the returned unreadable total.
        """
        end = _records._FILTER_RECORD_SCAN - 1
        scored: list[SortedSetPosition] = []
        truncated = False
        for key in thread_keys:
            window = (
                r.zrevrange(key, 0, end, withscores=True) if newest_first else r.zrange(key, 0, end, withscores=True)
            )
            fetched = await awaited(window)
            if len(fetched) >= _records._FILTER_RECORD_SCAN:
                truncated = True
            scored.extend(SortedSetPosition(score=float(score), member=_member(member)) for member, score in fetched)
        scored.sort(key=lambda position: (position.score, position.member), reverse=newest_first)
        matched: list[tuple[SortedSetPosition, ConversationRecord]] = []
        unreadable = 0
        for examined, position in enumerate(scored):
            if examined >= _records._FILTER_RECORD_SCAN:
                truncated = True
                break
            record = await self._load_searched_record(r, position.member)
            if record is None:
                unreadable += 1
                continue
            if _record_matches(record, needle):
                matched.append((position, record))
        records, following = page_past(matched, limit, past_position(after, descending=newest_first))
        return TranscriptPage(records=records, total=len(matched), truncated=truncated, next=following), unreadable

    async def search_route_messages(
        self, route_name: str, *, limit: int, after: RouteSearchPosition | None = None, q: str
    ) -> tuple[MessageSearchPage, int]:
        """Every record on ``route_name`` whose text matches ``q``, across ALL the route's threads, past ``after``.

        A BOUNDED nested scan (the route's threads newest-active first, then each thread's records newest
        first), since there is no per-route record index. The scan is bounded in BOTH dimensions: it visits
        at most :data:`_FILTER_THREAD_SCAN` threads and reads at most :data:`_FILTER_RECORD_SCAN` records,
        reporting ``truncated`` if either budget runs out before the route is exhausted. Bounding threads
        too is load-bearing: a route of many stranded members whose per-thread index is momentarily empty
        would otherwise let the thread loop run unbounded without ever spending a record. ``total`` is the
        number of matches found; the page is the first ``limit`` of them past ``after``. A member whose row
        is gone or unparseable is logged LOUDLY, skipped and COUNTED in the returned unreadable total, never
        a silent cut.
        """
        needle = q.lower()
        route_key = self.settings.keyspace.route_threads_key(route_name)
        matched: list[tuple[RouteSearchPosition, ConversationRecord]] = []
        examined = 0
        threads_examined = 0
        unreadable = 0
        truncated = False
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            async for thread in walk_members(r, route_key, descending=True, window=_records._FILTER_SCAN_WINDOW):
                if threads_examined >= _records._FILTER_THREAD_SCAN:
                    truncated = True
                    break
                threads_examined += 1
                (
                    thread_matches,
                    thread_examined,
                    hit_budget,
                    thread_unreadable,
                ) = await self._scan_thread_for_matches(
                    r, route_name, thread.member, needle, _records._FILTER_RECORD_SCAN - examined
                )
                matched += [
                    (RouteSearchPosition(thread=thread, record=place), record) for place, record in thread_matches
                ]
                examined += thread_examined
                unreadable += thread_unreadable
                if hit_budget:
                    truncated = True
                    break
        records, following = page_past(
            matched, limit, None if after is None else lambda position: position.follows(after)
        )
        return MessageSearchPage(records=records, total=len(matched), truncated=truncated, next=following), unreadable

    async def _scan_thread_for_matches(
        self, r: AsyncRedis, route_name: str, thread_id: str, needle: str, record_budget: int
    ) -> tuple[list[tuple[SortedSetPosition, ConversationRecord]], int, bool, int]:
        """Scan ONE thread's records newest first for ``needle``, reading at most ``record_budget`` records.

        Returns ``(matches, examined, hit_budget, unreadable)`` — the matching records with their places in the
        thread's index, how many records were examined, whether the budget ran out before the thread was
        exhausted, and how many members were unreadable (row gone or unparseable, logged LOUDLY by the shared
        loader).
        """
        thread_key = self.settings.keyspace.thread_index_key(route_name, thread_id)
        matches: list[tuple[SortedSetPosition, ConversationRecord]] = []
        examined = 0
        unreadable = 0
        async for position in walk_members(r, thread_key, descending=True, window=_records._FILTER_SCAN_WINDOW):
            if examined >= record_budget:
                return matches, examined, True, unreadable
            examined += 1
            record = await self._load_searched_record(r, position.member)
            if record is None:
                unreadable += 1
                continue
            if _record_matches(record, needle):
                matches.append((position, record))
        return matches, examined, False, unreadable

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
        for member in await awaited(r.zrevrange(thread_key, 0, _records._THREAD_SUMMARY_SCAN - 1)):
            message_id = _member(member)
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
            _records._THREAD_SUMMARY_SCAN,
        )
        return None
