"""The receipt flags and the per-participant last-outbound marker that order sends to one participant.

A receipt flag says one outbound provider id was reported delivered or failed; the receipt door writes
it before anything resolves the id, so a send on any process holding for that message reads it. The
marker names the last message sent to one participant conversation and when, so the next send there,
from any door, holds for its receipt. The marker lives one receipt wait; a flag lives the answer
retention, as every key an outbound id gets, since a receipt may land before the send that indexes its
message returns.

A flag is a hash of two fields: ``status``, the report, and ``errors``, the provider's detail as JSON.
The record scripts that take a flag onto a record read ``status`` alone, so the detail, written and read
back by Python's ``json`` only, never passes through Redis's stricter JSON decoder.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

from tai42_contract.conversations import DeliveryReceipt
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.conversations import records as _records
from tai42_skeleton.conversations.record_store_base import RecordStoreBase
from tai42_skeleton.utils.redis_typing import awaited, eval_script

# Writes a receipt flag only where none stands: the first report of a message is its flag, with its
# detail and its lifetime; a later report changes nothing. KEYS = the flag key. ARGV = status,
# errors_json, ttl_ms. Answers 1 written, 0 a flag already stood.
_SIGNAL_RECEIPT_LUA = """
-- conversations:receipt:signal
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
redis.call('HSET', KEYS[1], 'status', ARGV[1], 'errors', ARGV[2])
redis.call('PEXPIRE', KEYS[1], ARGV[3])
return 1
"""

# Deletes the marker only while it still names the message that was waited for, so a marker a newer
# send wrote meanwhile stands.
_CLEAR_PREVIOUS_OUTBOUND_LUA = """
local raw = redis.call('GET', KEYS[1])
if raw and cjson.decode(raw)['id'] == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


@dataclass(frozen=True)
class ReceiptFlag:
    """A provider's delivery receipt for one outbound id: its status and the provider's error detail."""

    status: DeliveryReceipt
    errors: Any


@dataclass(frozen=True)
class PreviousOutbound:
    """The last message sent to one participant conversation: its provider id and the time it was sent."""

    provider_message_id: str
    sent_at: float


def _text(raw: str | bytes) -> str:
    return raw.decode() if isinstance(raw, bytes) else raw


class RecordOutboundOrderMixin(RecordStoreBase):
    """The receipt flags and the last-outbound marker the order of sends to one participant reads."""

    async def signal_receipt(
        self, channel: str, provider_message_id: str, status: DeliveryReceipt, errors: Any = None
    ) -> None:
        """Flag ``provider_message_id`` on ``channel`` as reported ``status``, with the provider's ``errors``.

        The first report of a message is its flag; a later one leaves it as it is.
        """
        key = self.settings.keyspace.receipt_flag_key(channel, provider_message_id)
        ttl_ms = self.settings.answer_retention_ttl_seconds * 1000
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            await eval_script(r, _SIGNAL_RECEIPT_LUA, 1, key, status.value, json.dumps(errors, default=str), ttl_ms)

    async def receipt_flags(self, ids: list[tuple[str, str]]) -> list[ReceiptFlag | None]:
        """The receipt flag of each ``(channel, provider_message_id)``, in order; ``None`` where none landed."""
        if not ids:
            return []
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            pipe = r.pipeline(transaction=False)
            for channel, pid in ids:
                pipe.hmget(self.settings.keyspace.receipt_flag_key(channel, pid), ["status", "errors"])
            rows = await awaited(pipe.execute())
        flags: list[ReceiptFlag | None] = []
        for status, errors in rows:
            if status is None:
                flags.append(None)
                continue
            flags.append(ReceiptFlag(status=DeliveryReceipt(_text(status)), errors=json.loads(_text(errors))))
        return flags

    async def previous_outbound(self, channel: str, our_identity: str, client_address: str) -> PreviousOutbound | None:
        """The last message sent to the participant conversation, or ``None`` when no send there is still held for."""
        key = self.settings.keyspace.outbound_order_key(channel, our_identity, client_address)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            raw = await awaited(r.get(key))
        if raw is None:
            return None
        payload = json.loads(_text(raw))
        return PreviousOutbound(provider_message_id=payload["id"], sent_at=float(payload["sent_at"]))

    async def set_previous_outbound(
        self, channel: str, our_identity: str, client_address: str, provider_message_id: str, sent_at: float
    ) -> None:
        """Name ``provider_message_id``, sent at ``sent_at``, as the participant conversation's last message."""
        key = self.settings.keyspace.outbound_order_key(channel, our_identity, client_address)
        value = json.dumps({"id": provider_message_id, "sent_at": sent_at})
        ttl_ms = math.ceil(self.settings.delivery_receipt_wait_seconds) * 1000
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            await awaited(r.set(key, value, px=ttl_ms))

    async def clear_previous_outbound(
        self, channel: str, our_identity: str, client_address: str, provider_message_id: str
    ) -> None:
        """Drop the participant conversation's marker while it still names ``provider_message_id``."""
        key = self.settings.keyspace.outbound_order_key(channel, our_identity, client_address)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            await eval_script(r, _CLEAR_PREVIOUS_OUTBOUND_LUA, 1, key, provider_message_id)


__all__ = ["PreviousOutbound", "ReceiptFlag", "RecordOutboundOrderMixin"]
