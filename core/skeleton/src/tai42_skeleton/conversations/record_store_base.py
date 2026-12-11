"""The shared surface every record-store concern mixin is typed against.

The settings a mixin reads, the key-layout/codec primitives one concern implements and the others call
on the composed store, and the answer every write that can land a delivery outcome returns.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass

from tai42_skeleton.conversations.delivery_events import (
    announce_delivery_status,
    delivery_status_payload,
    unreadable_payload,
)
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.record_scripts import _F_STATUS
from tai42_skeleton.conversations.settings import ConversationsSettings

logger = logging.getLogger(__name__)


def _text(value: bytes | str | int) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


@dataclass(frozen=True)
class Landing:
    """A landing write's answer (``record_scripts._LANDING_LIB``).

    ``code`` and ``detail`` are the script's outcome; ``row`` is the record's hash as the write stored it
    when it landed the record in an announced status, else empty.
    """

    code: int
    detail: str
    row: dict[str, str]


def decode_landing(reply: list) -> Landing:
    """The :class:`Landing` a landing script's ``{code, detail, row}`` reply decodes to."""
    code, detail, flat = reply
    fields = [_text(item) for item in flat]
    return Landing(code=int(code), detail=_text(detail), row=dict(zip(fields[::2], fields[1::2], strict=True)))


class RecordStoreBase(ABC):
    """The persistence contract every concern mixin shares.

    The conversations settings, the three key-layout/codec primitives implemented once (by the write concern),
    the sweep-owned terminal transition the index concern reaches through ``self``, and the announce step
    every write that lands a delivery outcome takes — all shared by the delivery, send, write, index and
    query concerns on the composed store.
    """

    settings: ConversationsSettings

    @abstractmethod
    def _record_keys(
        self,
        message_id: str,
        target: DeliveryStatus | None = None,
        thread: ConversationRecord | None = None,
        *,
        route_row: bool = False,
    ) -> list[str]:
        """The keys a record-mutating script touches.

        ``[record key, every status index, the target status index, the record's two thread indexes,
        the routing row]``.
        """

    @abstractmethod
    def _index_score(self, status: DeliveryStatus, now: float) -> str:
        """The index member's score for ``status`` at ``now``.

        The row expiry for a terminal status, the grace deadline for ``provisional``, ``+inf`` for
        every other live status.
        """

    @abstractmethod
    def _from_hash(self, hashed: dict[str, str]) -> ConversationRecord:
        """The record a stored hash decodes to."""

    @abstractmethod
    async def mark_unreadable(self, message_id: str, now: float) -> int:
        """Move an unrecoverable sweep row to the terminal ``failed`` state (the delivery concern implements it)."""

    async def _announce_landed(self, message_id: str, landing: Landing) -> None:
        """Fire the delivery-status event for the row a landing write left, from the snapshot its script returned.

        Nothing fires when the answer carries no row: the write landed nothing, or landed a status the event
        does not announce. The snapshot was taken inside the write's own script, so the event names the state
        this write stored. A row that no longer decodes is logged at WARNING and announced with its id and
        status alone.
        """
        if not landing.row:
            return
        try:
            payload = delivery_status_payload(self._from_hash(landing.row))
        except (ValueError, KeyError):
            logger.warning(
                "conversations: record %s landed %r but does not decode; its delivery-status event names its id "
                "and status alone",
                message_id,
                landing.row[_F_STATUS],
                exc_info=True,
            )
            payload = unreadable_payload(message_id, landing.row[_F_STATUS])
        await announce_delivery_status(payload)
