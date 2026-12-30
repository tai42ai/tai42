"""The answer record itself (keyspace 2).

The key layout every mutating script takes, the content codec, and the create / turn-completion /
intake-lease / delete / read writes.
"""

from __future__ import annotations

import json
import logging
import time

from tai42_contract.conversations import ConversationRoute, door_channel
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.conversations import records as _records
from tai42_skeleton.conversations.models import (
    TERMINAL_STATUSES,
    ConversationRecord,
    DeliveryStatus,
    PersonThreadClosedError,
)
from tai42_skeleton.conversations.persons import thread_door
from tai42_skeleton.conversations.record_scripts import (
    _CLAIM_INTAKE_LUA,
    _COMPLETE_SILENT_LUA,
    _COMPLETE_TURN_LUA,
    _CREATE_LUA,
    _DELETE_LUA,
    _F_ASK_REPLY,
    _F_ATTEMPTS,
    _F_DATA,
    _F_FIRST_ANNOUNCED,
    _F_RECEIPTS,
    _F_SENDS,
    _F_SESSION_TURN_ENDED,
    _F_STATUS,
    _F_TURN_HANDED,
    _F_UPDATED,
    _INDEXED_STATUSES,
    _MERGE_RECORD_LUA,
    _NO_EXPIRY_SCORE,
    _SESSION_TURN_ENDED_LUA,
    _SUPERSEDE_RECORD_LUA,
    _TURN_HANDED_LUA,
    _TURN_TAKEN_BACK_LUA,
)
from tai42_skeleton.conversations.record_store_base import RecordStoreBase, decode_landing
from tai42_skeleton.conversations.route_settings import (
    named_route_settings,
    route_settings,
    thread_retention_ttl_seconds,
)
from tai42_skeleton.conversations.thread_ids import person_id_of
from tai42_skeleton.conversations.turn_handing import TurnHanding
from tai42_skeleton.utils.finite_json import finite_model_json
from tai42_skeleton.utils.redis_typing import awaited, eval_script

logger = logging.getLogger(__name__)

_DELIVERY_CONTROL = frozenset(
    {
        "delivery_status",
        "sends",
        "ask_reply",
        "attempts",
        "updated_at",
        "route_missing",
        "receipts",
        "first_announced_status",
    }
)

# The fields the content blob leaves to their own hash fields: the delivery control and the turn's handing.
_HASH_OWNED = _DELIVERY_CONTROL | {"memory_appended"}


def decode_receipts(hashed: dict[str, str]) -> dict[str, DeliveryStatus]:
    """The receipts a record's hash carries, by provider id; empty where it took none."""
    receipts = json.loads(hashed.get(_F_RECEIPTS) or "{}")
    return {pid: DeliveryStatus(status) for pid, status in receipts.items()}


class RecordWriteMixin(RecordStoreBase):
    """The answer record's key layout, codec and mutating writes (keyspace 2)."""

    # -- the key layout every record-mutating script takes --------------------

    def _record_keys(
        self,
        message_id: str,
        target: DeliveryStatus | None = None,
        thread: ConversationRecord | None = None,
        *,
        route_row: bool = False,
    ) -> list[str]:
        """The key list every record-mutating script takes.

        ``[record key, every status index, the target status index, the record's two thread indexes,
        the routing row]``. ``target`` is omitted only by a script that writes no status; ``thread`` only
        by one that touches no thread index; ``route_row`` is taken only by the create, which decides
        against it whether the route still routes.
        """
        keys = [self.settings.keyspace.record_key(message_id)]
        keys.extend(self.settings.keyspace.status_index_key(status.value) for status in _INDEXED_STATUSES)
        if target is not None:
            keys.append(self.settings.keyspace.status_index_key(target.value))
        if thread is not None:
            keys.append(self.settings.keyspace.thread_index_key(thread.route_name, thread.thread_id))
            keys.append(self.settings.keyspace.route_threads_key(thread.route_name))
            if route_row:
                keys.append(self.settings.keyspace.route_key(thread.route_name))
        return keys

    def _index_score(self, status: DeliveryStatus, now: float, retention_ttl_seconds: int) -> str:
        """The index member's score for ``status`` at ``now``.

        A terminal row's member scores its row expiry, ``retention_ttl_seconds`` on (swept with the row it names); a
        ``provisional`` one its grace deadline (the periodic sweep reads only the due ones); every
        other live one ``+inf``.
        """
        if status is DeliveryStatus.PROVISIONAL:
            return str(now + self.settings.delivery_grace_seconds)
        if status not in TERMINAL_STATUSES:
            return _NO_EXPIRY_SCORE
        return str(now + retention_ttl_seconds)

    # -- answer record (keyspace 2) ------------------------------------------

    def _content_blob(self, record: ConversationRecord) -> str:
        """The record's content JSON — every field except those kept in their own hash fields.

        The delivery-control fields and the turn's handing live in their own hash fields. A non-finite float in the
        record raises :class:`~tai42_skeleton.utils.finite_json.NonFiniteNumberError`, nothing written.
        """
        return finite_model_json(record, f"conversation record {record.message_id!r}", exclude=_HASH_OWNED)

    def _person_thread_keys(self, thread_id: str) -> list[str]:
        """A person thread's person row, erase-mark and recorded-routes keys; empty for any other thread."""
        person_id = person_id_of(thread_id)
        if person_id is None:
            return []
        return [
            self.settings.keyspace.person_key(person_id),
            self.settings.keyspace.person_erasing_key(person_id),
            self.settings.keyspace.person_thread_routes_key(person_id),
        ]

    def _inbound_keys(self, record: ConversationRecord) -> list[str]:
        """The message-ref and newest-inbound keys of the record's inbound medium id; empty when it carries none."""
        if record.inbound_message_id is None:
            return []
        channel = door_channel(record.door)
        if channel is None or record.our_identity is None:
            raise ValueError(
                f"record {record.message_id!r} carries inbound_message_id {record.inbound_message_id!r} "
                "but no channel and our_identity to key its message ref by"
            )
        keyspace = self.settings.keyspace
        return [
            keyspace.message_ref_key(channel, record.our_identity, record.client_address, record.inbound_message_id),
            keyspace.newest_inbound_key(channel, record.our_identity, record.client_address),
        ]

    async def create_record(
        self,
        record: ConversationRecord,
        *,
        route: ConversationRoute,
        intake_token: str | None = None,
        claim_key: str | None = None,
        refresh_mode: bool = False,
    ) -> str:
        """Persist a freshly minted record in the state it carries (always a create); return the owning id.

        The ``message_id`` is a fresh uuid4, or a caller's stable idempotency id its caller
        dedupes on before calling. A non-terminal record carries NO expiry until it
        reaches a terminal state; one created already terminal gets the retention TTL of ``route``.

        An ``accepted`` record REQUIRES ``intake_token`` and is created already holding that
        worker's intake lease; any other state requires none.

        ``claim_key`` (a channel or event dedupe key) claims the inbound pair in the same atomic
        step, under ``inbound_dedupe_ttl_seconds``: when another message already owns the pair
        NOTHING is written and that owner's id is returned. ``refresh_mode`` extends the thread's
        mode override and its stated language to the thread's own retention
        (:func:`~tai42_skeleton.conversations.route_settings.thread_retention_ttl_seconds`) in the same step (an
        absent one stays absent). Otherwise the record's own ``message_id`` is returned.

        The thread indexes are written only while the record's route still routes: a door
        resolves its route a round trip before this write, and a delete completing in that
        window has already reclaimed both indexes. The record still stands (its delivery is
        the sender's to finish), but no transcript names it — logged loudly, because a
        message answered against a route that vanished mid-turn is an operator's business.

        A person thread takes the record only while its person row stands and carries no erase mark;
        otherwise nothing is written and :class:`PersonThreadClosedError` is raised. Written into it,
        the record's route joins the person's recorded routes in the same step. The record's inbound
        medium id, when it carries one, is written to its message ref and set as its conversation's
        newest inbound in the same step.

        A record in a route-keyed thread stamps its writer on the thread in the same step, route
        gone or not: the person the target's index names for its door (:func:`persons.thread_door`
        of ``route``, the route the writer holds), or the door itself while nobody holds it.

        A record this call created in ``pending_delivery`` arms what its turn held for its reply
        before the call returns, so before the reply can be sent.
        """
        if route.route_name != record.route_name:
            raise ValueError(
                f"record {record.message_id} names route {record.route_name!r}, written under {route.route_name!r}"
            )
        if (record.delivery_status is DeliveryStatus.ACCEPTED) is not (intake_token is not None):
            raise ValueError(
                "an accepted record is created holding an intake lease and any other state without one; got "
                f"{record.delivery_status.value!r} with intake_token={intake_token!r}"
            )
        retention = route_settings(route, self.settings).answer_retention_ttl_seconds
        thread_retention = await thread_retention_ttl_seconds(record.thread_id, self.settings) if refresh_mode else ""
        now = time.time()
        terminal = record.delivery_status in TERMINAL_STATUSES
        ttl_ms = retention * 1000 if terminal else ""
        lease_until = now + self.settings.intake_claim_lease_seconds
        keys = self._record_keys(record.message_id, record.delivery_status, record, route_row=True)
        if claim_key is not None:
            keys.append(claim_key)
        if refresh_mode:
            keys.append(self.settings.keyspace.mode_key(record.thread_id))
            keys.append(self.settings.keyspace.thread_locale_key(record.thread_id))
        person_keys = self._person_thread_keys(record.thread_id)
        keys.extend(person_keys)
        inbound_keys = self._inbound_keys(record)
        keys.extend(inbound_keys)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            landing = decode_landing(
                await eval_script(
                    r,
                    _CREATE_LUA,
                    len(keys),
                    *keys,
                    self._content_blob(record),
                    record.delivery_status.value,
                    json.dumps([sent.model_dump(mode="json") for sent in record.sends]),
                    record.attempts,
                    record.updated_at,
                    ttl_ms,
                    f"{intake_token}:{lease_until}" if intake_token is not None else "",
                    record.message_id,
                    self._index_score(record.delivery_status, now, retention),
                    record.thread_id,
                    record.created_at,
                    self.settings.inbound_dedupe_ttl_seconds if claim_key is not None else "",
                    thread_retention,
                    "1" if person_keys else "",
                    record.route_name,
                    retention * 1000 if inbound_keys else "",
                    thread_door(route, record.thread_id) or "",
                    self.settings.keyspace.writer_prefixes(),
                    record.inbound_message_id or "",
                )
            )
        await self._announce_landed(record.message_id, landing)
        indexed, owner = landing.code, landing.detail
        if indexed == -2:
            raise PersonThreadClosedError(record.thread_id)
        if indexed < 0:
            return owner
        if not indexed:
            logger.warning(
                "conversations: route %r stopped routing while record %r was being accepted; the record stands "
                "but its thread indexes were not written, so no transcript names it",
                record.route_name,
                record.message_id,
            )
        if record.delivery_status is DeliveryStatus.PENDING_DELIVERY:
            await self._announce_completed(record)
        return owner

    async def complete_turn(self, record: ConversationRecord) -> int:
        """Move an intake record from ``accepted`` to ``pending_delivery`` carrying its turn's outcome.

        Returns 1 transitioned, 0 no longer at intake, -1 gone. Guarded on the current status, so a late
        turn and a re-drive cannot both write an outcome. A transition arms what the turn held for its
        reply before the reply can be sent.
        """
        if record.delivery_status is not DeliveryStatus.PENDING_DELIVERY:
            raise ValueError(f"complete_turn writes a pending_delivery record, got {record.delivery_status.value!r}")
        keys = self._record_keys(record.message_id, DeliveryStatus.PENDING_DELIVERY, record)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            code = int(
                await eval_script(
                    r,
                    _COMPLETE_TURN_LUA,
                    len(keys),
                    *keys,
                    self._content_blob(record),
                    record.updated_at,
                    record.message_id,
                    _NO_EXPIRY_SCORE,
                    record.thread_id,
                )
            )
        if code == 1:
            await self._announce_completed(record)
        return code

    async def complete_record(self, record: ConversationRecord) -> int:
        """Move an intake record to the completed ``record``'s outcome by the transition its status takes.

        A terminal ``silent`` record takes :meth:`complete_silent`, a terminal ``superseded`` one
        :meth:`supersede_record`, and every other completed record (``pending_delivery``) takes
        :meth:`complete_turn`. Returns that transition's guarded write count: 1 transitioned, 0 no
        longer at intake, -1 gone.
        """
        if record.delivery_status is DeliveryStatus.SILENT:
            return await self.complete_silent(record)
        if record.delivery_status is DeliveryStatus.SUPERSEDED:
            return await self.supersede_record(record)
        return await self.complete_turn(record)

    async def complete_silent(self, record: ConversationRecord) -> int:
        """Move an intake record from ``accepted`` straight to terminal ``silent``, applying the retention TTL.

        A turn that sends nothing: a designed silence, or a failed turn owed no line. Returns 1
        transitioned, 0 no longer at intake, -1 gone. Guarded on the current status, so a late turn
        and a re-drive cannot both write an outcome.
        """
        if record.delivery_status is not DeliveryStatus.SILENT:
            raise ValueError(f"complete_silent writes a silent record, got {record.delivery_status.value!r}")
        retention = (await named_route_settings(record.route_name, self.settings)).answer_retention_ttl_seconds
        # One fresh ``now`` feeds both the index member's expiry score and the ``updated_at``
        # field, so the member's score tracks the row's own TTL clock — the sibling terminal
        # writes' idiom.
        now = time.time()
        keys = self._record_keys(record.message_id, DeliveryStatus.SILENT, record)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            landing = decode_landing(
                await eval_script(
                    r,
                    _COMPLETE_SILENT_LUA,
                    len(keys),
                    *keys,
                    self._content_blob(record),
                    now,
                    retention * 1000,
                    record.message_id,
                    self._index_score(DeliveryStatus.SILENT, now, retention),
                    record.thread_id,
                )
            )
        await self._announce_landed(record.message_id, landing)
        return landing.code

    async def _overlap_terminal(self, record: ConversationRecord, target: DeliveryStatus, script: str) -> int:
        """Move an intake record from ``accepted`` straight to a terminal overlap ``target``, applying the TTL.

        The channel-door outcome for a ``merged``/``superseded`` message; ``record`` carries the
        terminal state and its ``successor_id``. Returns 1 transitioned, 0 no longer at intake, -1
        gone. Guarded on the current status, so an overlap decision and a re-drive cannot both write
        an outcome. The ``complete_silent`` shape.
        """
        if record.delivery_status is not target:
            raise ValueError(
                f"{target.value} write expects a {target.value} record, got {record.delivery_status.value!r}"
            )
        retention = (await named_route_settings(record.route_name, self.settings)).answer_retention_ttl_seconds
        # One fresh ``now`` feeds both the index member's expiry score and ``updated_at``, so the
        # member's score tracks the row's own TTL clock — the sibling terminal writes' idiom.
        now = time.time()
        keys = self._record_keys(record.message_id, target, record)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            landing = decode_landing(
                await eval_script(
                    r,
                    script,
                    len(keys),
                    *keys,
                    self._content_blob(record),
                    now,
                    retention * 1000,
                    record.message_id,
                    self._index_score(target, now, retention),
                    record.thread_id,
                )
            )
        await self._announce_landed(record.message_id, landing)
        return landing.code

    async def merge_record(self, record: ConversationRecord) -> int:
        """Move an intake record from ``accepted`` to terminal ``merged`` — a channel-door message carried onward.

        A message whose text rode a later turn: nothing is ever sent and the retention TTL is applied
        in the same step. ``record`` names its successor turn in ``successor_id``. Returns 1
        transitioned, 0 no longer at intake, -1 gone.
        """
        return await self._overlap_terminal(record, DeliveryStatus.MERGED, _MERGE_RECORD_LUA)

    async def supersede_record(self, record: ConversationRecord) -> int:
        """Move an intake record from ``accepted`` to terminal ``superseded`` — a channel-door message dropped.

        A message dropped in favour of a later turn: nothing is ever sent and the retention TTL is
        applied in the same step. ``record`` names its successor turn in ``successor_id``. Returns 1
        transitioned, 0 no longer at intake, -1 gone.
        """
        return await self._overlap_terminal(record, DeliveryStatus.SUPERSEDED, _SUPERSEDE_RECORD_LUA)

    async def claim_intake(self, message_id: str, now: float, token: str, lease_seconds: float) -> int:
        """Take (or refresh) the intake lease on ``message_id`` under ``token``, leased for ``lease_seconds``.

        Returns 1 when held, 0 when a DIFFERENT worker's lease is still live, -1 when the record is gone,
        -2 when it has left intake. The worker running the turn refreshes its own lease; a re-drive may adopt
        only a LAPSED one, so a live turn is never reaped.
        """
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            return int(
                await eval_script(
                    r,
                    _CLAIM_INTAKE_LUA,
                    1,
                    self.settings.keyspace.record_key(message_id),
                    now,
                    lease_seconds,
                    token,
                )
            )

    async def mark_turn_handed(self, message_id: str, handing: TurnHanding) -> None:
        """Record ``handing`` of ``message_id``'s message to its target, the turn on it to run.

        The record reads ``target_action`` ``"started"`` and the handing's target, ``unseen_pending`` and
        ``memory_appended`` from then on, whatever later writes of the record carry. A record that is gone raises.
        """
        key = self.settings.keyspace.record_key(message_id)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            written = int(await eval_script(r, _TURN_HANDED_LUA, 1, key, handing.model_dump_json()))
        if written != 1:
            raise RuntimeError(f"conversations: record {message_id!r} is gone; its turn's handing cannot be recorded")

    async def turn_handed(self, message_id: str) -> bool:
        """Whether the handing of ``message_id``'s message to its target stands: written and not taken back."""
        key = self.settings.keyspace.record_key(message_id)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            return bool(await awaited(r.hexists(key, _F_TURN_HANDED)))

    async def take_back_turn_handed(self, message_id: str) -> bool:
        """Take back the handing of ``message_id``'s message; ``False`` where the record is gone.

        The record reads the facts its turn's completion wrote again, and the target is handed its lines again.
        """
        key = self.settings.keyspace.record_key(message_id)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            return int(await eval_script(r, _TURN_TAKEN_BACK_LUA, 1, key)) == 1

    async def end_session_turn(self, message_id: str) -> bool:
        """Record that the session's turn on ``message_id``'s message is over; ``False`` where the record is gone.

        The record's ``reply_pending`` reads ``False`` from then on, whatever later writes of the record carry.
        """
        key = self.settings.keyspace.record_key(message_id)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            return int(await eval_script(r, _SESSION_TURN_ENDED_LUA, 1, key)) == 1

    async def delete_record(self, record: ConversationRecord) -> bool:
        """Delete a record and its index membership outright, returning whether one was removed.

        The abort path for an accept that lost the inbound claim and so owns nothing. Takes the record,
        not its id: the thread it is indexed under is named by the record alone.
        """
        keys = self._record_keys(record.message_id, thread=record)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            return bool(
                await eval_script(
                    r,
                    _DELETE_LUA,
                    len(keys),
                    *keys,
                    record.message_id,
                    record.thread_id,
                    self.settings.keyspace.receipt_flag_prefixes(),
                )
            )

    async def get_record(self, message_id: str) -> ConversationRecord | None:
        """The record for ``message_id``, or ``None`` when no such record exists."""
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            hashed = await awaited(r.hgetall(self.settings.keyspace.record_key(message_id)))
        if not hashed:
            return None
        return self._from_hash(hashed)

    def _from_hash(self, hashed: dict[str, str]) -> ConversationRecord:
        data = json.loads(hashed[_F_DATA])
        data[_F_STATUS] = hashed[_F_STATUS]
        data[_F_SENDS] = json.loads(hashed[_F_SENDS])
        reply = hashed.get(_F_ASK_REPLY)
        data[_F_ASK_REPLY] = json.loads(reply) if reply else None
        data[_F_ATTEMPTS] = int(hashed[_F_ATTEMPTS])
        data[_F_UPDATED] = float(hashed[_F_UPDATED])
        data["route_missing"] = hashed.get("route_missing") == "1"
        handed = hashed.get(_F_TURN_HANDED)
        if handed:
            handing = TurnHanding.model_validate_json(handed)
            data["target_action"] = "started"
            data["target_kind"], data["target_name"] = handing.target
            data["unseen_pending"] = handing.unseen_pending
            data["memory_appended"] = handing.memory_appended
        if _F_SESSION_TURN_ENDED in hashed:
            data["reply_pending"] = False

        data[_F_RECEIPTS] = decode_receipts(hashed)
        first_announced = hashed.get(_F_FIRST_ANNOUNCED)
        data["first_announced_status"] = DeliveryStatus(first_announced) if first_announced else None
        return ConversationRecord.model_validate(data)
