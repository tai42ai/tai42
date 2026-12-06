"""The read-model data shapes the record store's listing and transcript doors return.

Thread summaries, paged threads/records, and the pending-delivery view.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, get_args

from tai42_kit.utils.keyset_paging import decode_cursor, pack_cursor

from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.utils.sorted_set_keyset import SortedSetPosition

#: The transcript orders the transcript door serves: ``asc`` is the transcript order (oldest first),
#: ``desc`` the live-tail order, where page 1 always holds the newest messages.
TranscriptOrder = Literal["asc", "desc"]
TRANSCRIPT_ORDERS = get_args(TranscriptOrder)


@dataclass(frozen=True)
class ThreadSummary:
    """One thread as the route's thread listing shows it.

    Its newest record's address, state and moment, plus how many records the thread still holds.
    """

    thread_id: str
    client_address: str
    last_activity_at: float
    message_count: int
    last_delivery_status: DeliveryStatus


@dataclass(frozen=True)
class ThreadPage:
    """One page of a route's threads, newest activity first, with the total the page was cut from.

    ``next`` is the place in the route's activity index the next page reads after, ``None`` when no
    thread lies past the page.

    That total is the route's indexed thread count for an unfiltered listing, or the number of
    matches a bounded filter scan FOUND. ``truncated`` is True when a filter scan spent its
    budget before the index was exhausted, so the page (and ``total``) is a bounded view and
    matches may lie beyond it — surfaced LOUDLY, never a silent cut.
    """

    threads: list[ThreadSummary]
    total: int
    truncated: bool = False
    next: SortedSetPosition | None = None


@dataclass(frozen=True)
class TranscriptPage:
    """One page of a thread's records, in the read's requested direction, with the total it was cut from.

    Oldest first by default, newest first under ``newest_first``. For an unfiltered read that total
    is the thread's indexed record count and a ``total`` of 0 is a thread the index no longer holds
    at all; for a ``q`` search it is the number of matches a bounded scan FOUND. ``truncated`` is
    True when a search spent its budget before the index was exhausted, so matches may lie beyond
    the page — surfaced LOUDLY, never a silent cut. ``next`` is the place in the thread's index the
    next page reads after, ``None`` when no record lies past the page.
    """

    records: list[ConversationRecord]
    total: int
    truncated: bool = False
    next: SortedSetPosition | None = None


@dataclass(frozen=True, slots=True)
class RouteSearchPosition:
    """A route search match's place: its thread's place in the route's activity index, then its own in the thread's.

    The search walks both newest first, so a place past another is lower in that pair's order.
    """

    thread: SortedSetPosition
    record: SortedSetPosition

    def follows(self, boundary: RouteSearchPosition) -> bool:
        """Whether this place lies past ``boundary`` in the search's order."""
        mine = (self.thread.score, self.thread.member, self.record.score, self.record.member)
        theirs = (boundary.thread.score, boundary.thread.member, boundary.record.score, boundary.record.member)
        return mine < theirs

    def to_token(self) -> str:
        """The place as an opaque page cursor."""
        return pack_cursor(*self.thread.to_parts(), *self.record.to_parts())

    @classmethod
    def from_token(cls, token: str) -> RouteSearchPosition:
        """The place a :meth:`to_token` cursor names; :class:`MalformedCursorError` for any other token."""
        return decode_cursor(token, 4, cls._from_parts)

    @classmethod
    def _from_parts(cls, thread_score: str, thread_id: str, record_score: str, message_id: str) -> RouteSearchPosition:
        return cls(
            thread=SortedSetPosition.from_parts(thread_score, thread_id),
            record=SortedSetPosition.from_parts(record_score, message_id),
        )


@dataclass(frozen=True)
class MessageSearchPage:
    """One page of a route search's matches, newest-active thread first, with the matches the bounded scan found.

    ``truncated`` is True when the scan spent a budget before the route was exhausted; ``next`` is the
    place the next page reads after, ``None`` when no match lies past the page.
    """

    records: list[ConversationRecord]
    total: int
    truncated: bool
    next: RouteSearchPosition | None


@dataclass(frozen=True)
class PendingWork:
    """A non-terminal record a delivery pass found.

    Carries the control fields it needs to decide the next move.
    """

    message_id: str
    delivery_status: DeliveryStatus
    attempts: int
    grace_deadline: float | None
