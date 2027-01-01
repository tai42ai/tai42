"""The shared surface every record-store concern mixin is typed against.

The settings a mixin reads, the manager that built the store, the key-layout/codec primitives one
concern implements and the others call on the composed store, and the answer every write that can land
a delivery outcome returns.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tai42_kit.clients.redis_text import redis_text

from tai42_skeleton.conversations.delivery_events import (
    announce_delivery_status,
    delivery_status_payload,
    unreadable_payload,
)
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.outcome_settle import arm_outcome_writes, settle_outcome_writes
from tai42_skeleton.conversations.record_scripts import _F_STATUS
from tai42_skeleton.conversations.settings import ConversationsSettings

if TYPE_CHECKING:
    from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager

logger = logging.getLogger(__name__)


def _text(value: bytes | str | int) -> str:
    return str(value) if isinstance(value, int) else redis_text(value)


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

    The conversations settings, the manager that built the store, the three key-layout/codec primitives
    implemented once (by the write concern), the sweep-owned terminal transition the index concern
    reaches through ``self``, and the announce step every write that lands a delivery outcome takes.
    """

    settings: ConversationsSettings
    manager: BaseConversationsManager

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
    def _index_score(self, status: DeliveryStatus, now: float, retention_ttl_seconds: int) -> str:
        """The index member's score for ``status`` at ``now``.

        The row expiry, ``retention_ttl_seconds`` on, for a terminal status, the grace deadline for
        ``provisional``, ``+inf`` for every other live status.
        """

    @abstractmethod
    def _from_hash(self, hashed: dict[str, str]) -> ConversationRecord:
        """The record a stored hash decodes to."""

    @abstractmethod
    async def mark_unreadable(self, message_id: str, now: float) -> int:
        """Move an unrecoverable sweep row to the terminal ``failed`` state (the delivery concern implements it)."""

    async def _announce_completed(self, record: ConversationRecord) -> None:
        """Arm what ``record``'s turn held for its reply, now that the record entered ``pending_delivery``.

        Called after the write and before the reply can be sent, so the turn's held writes block the
        other turns on their subjects from before the send until the landing settles them
        (:func:`~tai42_skeleton.conversations.outcome_settle.arm_outcome_writes`).
        """
        await arm_outcome_writes(record)

    async def _announce_landed(self, message_id: str, landing: Landing) -> None:
        """Settle the landed turn's held state writes, then fire the delivery-status event, from the script's snapshot.

        Nothing happens when the answer carries no row: the write landed nothing, or landed a status the
        event does not announce. The snapshot was taken inside the write's own script, so both steps read
        the state this write stored. The record settles the writes its turn held for the reply's outcome
        (:func:`~tai42_skeleton.conversations.outcome_settle.settle_outcome_writes`). A row that no longer
        decodes settles nothing, is logged at WARNING and is announced with its id and status alone.
        """
        if not landing.row:
            return
        try:
            record = self._from_hash(landing.row)
        except (ValueError, KeyError):
            logger.warning(
                "conversations: record %s landed %r but does not decode; it settles no held state writes and its "
                "delivery-status event names its id and status alone",
                message_id,
                landing.row[_F_STATUS],
                exc_info=True,
            )
            await announce_delivery_status(unreadable_payload(message_id, landing.row[_F_STATUS]))
            return
        await settle_outcome_writes(record)
        await announce_delivery_status(delivery_status_payload(record))
