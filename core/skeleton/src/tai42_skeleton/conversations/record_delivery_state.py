"""The delivery-state machine over an answer record.

The exactly-once send lease and the provisional / delivered / failed / receipt transitions,
plus the outbound reverse index (keyspace 3), the message refs and each conversation's newest inbound.
"""

from __future__ import annotations

import json
import logging

from tai42_contract.conversations import DeliveryReceipt
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.conversations import records as _records
from tai42_skeleton.conversations.models import DeliveryStatus, SentMessage
from tai42_skeleton.conversations.record_keys import _member
from tai42_skeleton.conversations.record_scripts import (
    _BUMP_ATTEMPT_LUA,
    _CLAIM_DELIVERY_LUA,
    _DELIVERED_LUA,
    _FAILED_LUA,
    _PROVISIONAL_LUA,
    _RECEIPT_LUA,
    _UNREADABLE_LUA,
)
from tai42_skeleton.conversations.record_send_scripts import (
    _INDEX_OUTBOUND_LUA,
)
from tai42_skeleton.conversations.record_store_base import RecordStoreBase, decode_landing
from tai42_skeleton.utils.redis_typing import awaited, eval_script

logger = logging.getLogger(__name__)


def _sends_json(sends: list[SentMessage]) -> str:
    return json.dumps([sent.model_dump(mode="json") for sent in sends])


class RecordDeliveryMixin(RecordStoreBase):
    """The send lease, the delivery-state transitions, and the outbound reverse index."""

    async def claim_delivery(self, message_id: str, now: float, token: str, lease_seconds: float) -> int:
        """Take (or refresh) the exactly-once delivery lease on ``message_id`` under ``token`` for ``lease_seconds``.

        Returns 1 when won, 0 when the record is already sent (provisional) or terminal or a
        different worker holds a live lease, -1 when the record is gone, -2 when it is still at
        intake and carries no answer. Only a ``pending_delivery`` record is claimable for a send.
        The token holder re-claiming extends its own lease; a different token waits for expiry.
        """
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            return int(
                await eval_script(
                    r,
                    _CLAIM_DELIVERY_LUA,
                    1,
                    self.settings.keyspace.record_key(message_id),
                    now,
                    lease_seconds,
                    token,
                )
            )

    async def bump_attempt(self, message_id: str) -> int:
        """Increment and return the record's attempt count — one per send attempt.

        -1 when the record is gone, and nothing is written.
        """
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            return int(await eval_script(r, _BUMP_ATTEMPT_LUA, 1, self.settings.keyspace.record_key(message_id)))

    async def mark_provisional(
        self, message_id: str, sends: list[SentMessage], attempts: int, now: float, token: str
    ) -> int:
        """Move ``message_id`` to ``provisional`` awaiting an async delivery receipt or grace expiry.

        Returns 1 transitioned, 0 already terminal, -1 gone, -3 a different worker's live lease. A
        receipt that arrived during the send is applied in this same step, straight to its terminal
        (skipping ``provisional``): 2 when the parked receipt was ``delivered``, 3 when it was
        ``failed``. ``token`` is the delivery lease this caller holds.
        """
        grace_deadline = now + self.settings.delivery_grace_seconds
        keys = self._record_keys(message_id, DeliveryStatus.PROVISIONAL)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            landing = decode_landing(
                await eval_script(
                    r,
                    _PROVISIONAL_LUA,
                    len(keys),
                    *keys,
                    _sends_json(sends),
                    attempts,
                    grace_deadline,
                    now,
                    token,
                    message_id,
                    self._index_score(DeliveryStatus.PROVISIONAL, now),
                    self.settings.answer_retention_ttl_seconds * 1000,
                    self._index_score(DeliveryStatus.DELIVERED, now),
                )
            )
        await self._announce_landed(message_id, landing)
        return landing.code

    async def mark_delivered(
        self, message_id: str, sends: list[SentMessage], attempts: int, now: float, token: str
    ) -> int:
        """Terminal delivered write with the retention TTL.

        Returns 1 transitioned, 0 already delivered, -1 gone, -2 already failed, -3 a different
        worker's live lease. ``token`` is the delivery lease this caller holds.
        """
        keys = self._record_keys(message_id, DeliveryStatus.DELIVERED)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            landing = decode_landing(
                await eval_script(
                    r,
                    _DELIVERED_LUA,
                    len(keys),
                    *keys,
                    _sends_json(sends),
                    attempts,
                    now,
                    self.settings.answer_retention_ttl_seconds * 1000,
                    token,
                    message_id,
                    self._index_score(DeliveryStatus.DELIVERED, now),
                )
            )
        await self._announce_landed(message_id, landing)
        return landing.code

    async def mark_failed(
        self, message_id: str, attempts: int, now: float, token: str, *, sends: list[SentMessage]
    ) -> int:
        """Terminal failed write with the retention TTL, recording the parts already sent (``sends``).

        Returns 1 transitioned, 0 already failed, -1 gone, -2 the send already completed
        (delivered/shed/provisional), -3 a different worker's live lease. ``token`` is the delivery
        lease this caller holds.

        A sender-side failure that reaches this real terminal beats a receipt only staged against
        an in-flight record: the Lua drops the staged ``pending_receipt`` in the same step and
        signals it with code 2, which this wrapper logs at WARNING (the drop is operator-visible)
        and remaps to 1 — the record's failed state is the truthful outcome, so the drop is a
        defined, logged next state, never an error hidden.
        """
        keys = self._record_keys(message_id, DeliveryStatus.FAILED)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            landing = decode_landing(
                await eval_script(
                    r,
                    _FAILED_LUA,
                    len(keys),
                    *keys,
                    attempts,
                    now,
                    self.settings.answer_retention_ttl_seconds * 1000,
                    token,
                    message_id,
                    self._index_score(DeliveryStatus.FAILED, now),
                    _sends_json(sends),
                )
            )
        await self._announce_landed(message_id, landing)
        result = landing.code
        if result == 2:
            logger.warning(
                "conversations: record %r failed while a receipt was parked; the parked receipt is dropped "
                "— the send-side terminal is the outcome",
                message_id,
            )
            return 1
        return result

    async def mark_unreadable(self, message_id: str, now: float) -> int:
        """Move an unrecoverable sweep row to the terminal ``failed`` state, applying the retention TTL.

        The sweep-owned terminal primitive: it holds no delivery lease, so it threads no token or
        ``attempts`` and reads a corrupt row's status opaquely. Returns 1 transitioned, 0 already
        failed, -1 the row is gone, -2 the send already completed (delivered/shed), -3 a DIFFERENT
        worker holds a live delivery lease — in which case the row is left to that holder (it finishes
        it, or its lease lapses and the next sweep transitions it) and the -3 is logged at WARNING, a
        defined next state, never a swallow.

        A corrupt row that carried a staged receipt has it dropped in the same step, signalled by
        code 2, which this wrapper logs at WARNING and remaps to 1: first terminal wins, the sweep's
        failed state is the truthful outcome and the drop is operator-visible, never hidden.
        """
        keys = self._record_keys(message_id, DeliveryStatus.FAILED)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            landing = decode_landing(
                await eval_script(
                    r,
                    _UNREADABLE_LUA,
                    len(keys),
                    *keys,
                    now,
                    self.settings.answer_retention_ttl_seconds * 1000,
                    message_id,
                    self._index_score(DeliveryStatus.FAILED, now),
                )
            )
        await self._announce_landed(message_id, landing)
        result = landing.code
        if result == 2:
            logger.warning(
                "conversations: record %r unreadable while a receipt was parked; the parked receipt is dropped "
                "— the send-side terminal is the outcome",
                message_id,
            )
            return 1
        if result == -3:
            logger.warning(
                "conversations: record %r is under a live foreign delivery lease; left to its holder this sweep",
                message_id,
            )
        return result

    async def ingest_receipt(
        self, message_id: str, channel: str, provider_message_id: str, receipt: DeliveryReceipt, now: float
    ) -> int:
        """Ingest an out-of-band receipt for the outbound ``provider_message_id`` on ``channel``.

        Returns 1 transitioned (a ``provisional`` record settled), 2 parked (the record's send is
        still in flight — the receipt is staged and applied by the completing provisional write), 0
        already in the receipt's terminal state or re-parked to the same target, -1 gone, -2 a
        conflicting terminal or a different target already parked, -3 the id resolved to a record in
        a state that never sent an answer. While the record's send is in flight the id's receipt flag
        is kept for the answer retention, whatever the record's verdict: a worker that resumes the send
        reads it.
        """
        target = DeliveryStatus.DELIVERED if receipt is DeliveryReceipt.DELIVERED else DeliveryStatus.FAILED
        keys = self._record_keys(message_id, target)
        keys.append(self.settings.keyspace.receipt_flag_key(channel, provider_message_id))
        return await self._apply_receipt(keys, message_id, target, now)

    async def confirm_after_grace(self, message_id: str, now: float) -> int:
        """Confirm ``message_id`` ``delivered`` because its grace window elapsed with no receipt.

        The record step a ``delivered`` receipt takes, with no provider id: a record a receipt already
        made terminal is left as it is. Returns :meth:`ingest_receipt`'s codes.
        """
        keys = self._record_keys(message_id, DeliveryStatus.DELIVERED)
        return await self._apply_receipt(keys, message_id, DeliveryStatus.DELIVERED, now)

    async def _apply_receipt(self, keys: list[str], message_id: str, target: DeliveryStatus, now: float) -> int:
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            landing = decode_landing(
                await eval_script(
                    r,
                    _RECEIPT_LUA,
                    len(keys),
                    *keys,
                    target.value,
                    now,
                    self.settings.answer_retention_ttl_seconds * 1000,
                    message_id,
                    self._index_score(target, now),
                )
            )
        await self._announce_landed(message_id, landing)
        return landing.code

    # -- outbound reverse index (keyspace 3) ---------------------------------

    async def index_outbound(
        self, channel: str, our_identity: str, client_address: str, outbound_ids: list[str], message_id: str
    ) -> int:
        """Map each sent provider id back to ``message_id``: keyspace 3 for receipts and the message refs.

        One script on the record's row, idempotent per (key, record), so re-indexing a chunk that
        is already indexed changes nothing. ``client_address`` is the address inbound uses for the
        participant (the record's own). Written with the retention TTL; a receipt flag an id's early
        receipt already set is kept for the retention too, since the record's send is in flight. Returns 1
        written (or nothing to write), -1 the row is gone and nothing was written.
        """
        ids = list(dict.fromkeys(outbound_ids))
        if not ids:
            return 1
        keys = [self.settings.keyspace.record_key(message_id)]
        keys.extend(self.settings.keyspace.outbound_index_key(channel, pid) for pid in ids)
        keys.extend(self.settings.keyspace.message_ref_key(channel, our_identity, client_address, pid) for pid in ids)
        keys.extend(self.settings.keyspace.receipt_flag_key(channel, pid) for pid in ids)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            return int(
                await eval_script(
                    r,
                    _INDEX_OUTBOUND_LUA,
                    len(keys),
                    *keys,
                    message_id,
                    self.settings.answer_retention_ttl_seconds * 1000,
                    len(ids),
                )
            )

    async def resolve_message_ref(
        self, channel: str, our_identity: str, client_address: str, medium_message_id: str
    ) -> list[str]:
        """Every record ``message_id`` carrying ``medium_message_id``, in the order they were written.

        Only members whose record still exists are returned, so a record past its retention is a
        miss; an id that was never ours, or whose records are all gone, answers ``[]``.
        """
        key = self.settings.keyspace.message_ref_key(channel, our_identity, client_address, medium_message_id)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            members = [_member(member) for member in await awaited(r.lrange(key, 0, -1))]
            return [
                message_id
                for message_id in members
                if await awaited(r.exists(self.settings.keyspace.record_key(message_id)))
            ]

    async def newest_inbound_message_id(
        self, channel: str, our_identity: str | None, client_address: str
    ) -> str | None:
        """The medium id of the newest message the participant sent on this conversation, or ``None``.

        ``None`` when no such message was recorded within the answer retention. A conversation keyed
        without our identity holds no message ref, so it has no newest inbound either.
        """
        if our_identity is None:
            return None
        key = self.settings.keyspace.newest_inbound_key(channel, our_identity, client_address)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            raw = await awaited(r.get(key))
        if raw is None:
            return None
        return raw.decode() if isinstance(raw, bytes) else raw

    async def record_newest_inbound(
        self, channel: str, our_identity: str, client_address: str, medium_message_id: str
    ) -> None:
        """Set ``medium_message_id`` as the newest message the participant sent on this conversation.

        Kept for the answer retention from this write. A store fault raises.
        """
        key = self.settings.keyspace.newest_inbound_key(channel, our_identity, client_address)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            await awaited(r.set(key, medium_message_id, px=self.settings.answer_retention_ttl_seconds * 1000))

    async def resolve_outbound(self, channel: str, outbound_id: str) -> str | None:
        """The ``message_id`` an outbound provider id maps to, or ``None`` when the index holds no such id.

        An unknown id, or one already swept.
        """
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            raw = await awaited(r.get(self.settings.keyspace.outbound_index_key(channel, outbound_id)))
        if raw is None:
            return None
        return raw.decode() if isinstance(raw, bytes) else raw
