"""Stand-ins a channel door's tests bind: the app's facets it calls and the Redis its stores use.

``StubChannels`` records what a channel registers and plays the shared inbound-answer ladder, the
claim of an answer and a form's reaction with the outcome a test sets. ``StubConversations``
records what a door bridges, applies the delivery-receipt seam's contract to the records a test
seeds and answers which routes a principal reads. ``CorrelationStoreRedis`` keeps a
channel's correlation keys in memory and runs the reply window's advance, the pending reply's
withdrawal and the inbound-delivery scripts in Python; ``run_inbound_delivery_script`` is the
inbound-delivery scripts' Python form for any other in-memory Redis.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable, Collection, Sequence
from types import SimpleNamespace
from typing import Any

from tai42_contract.channels import (
    AnswerClaim,
    AnswerClaimOutcome,
    InboundAnswerOutcome,
    InboundAnswerResult,
    MessageReactionIn,
    ReactionClaim,
)
from tai42_contract.conversations.receipts import DeliveryReceipt

from tai42_kit.conversations.inbound_claim import _CLAIM_LUA, _COMPLETE_LUA, _RELEASE_LUA
from tai42_kit.conversations.pending_reply import _RELEASE_PENDING_REPLY_FOR_LUA
from tai42_kit.conversations.reply_window import _ADVANCE_REPLY_WINDOW_LUA

__all__ = ["CorrelationStoreRedis", "StubChannels", "StubConversations", "run_inbound_delivery_script"]

_RELEASING_OUTCOMES = (InboundAnswerOutcome.FORWARDED, InboundAnswerOutcome.BRIDGED)


class StubChannels:
    """The ``channels`` facet: registrations, door declarations, send receipts and the inbound answers' claims.

    A channel registered twice under one name is refused, as the real facet refuses it. Each
    inbound answer is recorded in ``inbound_calls`` and answered with ``inbound_outcome`` and the
    retry reason and field a test set, or raises ``inbound_error`` when it is set. As the real
    ladder does, a forwarded or bridged outcome releases the correlation through the store it was
    handed. Each claimed answer is recorded in ``claim_calls`` and answered with ``claim_result``, or
    raises ``claim_error`` when it is set; each reaction is recorded in ``react_calls`` and answered
    with ``react_result``, or raises ``react_error``. ``probe_interval`` is the probe interval, in
    seconds. Each send receipt is recorded in ``send_receipt_calls`` and answered with
    ``send_receipt_result``.
    """

    def __init__(self) -> None:
        """Start with nothing registered and the per-test state of :meth:`reset`."""
        self.registered: dict[str, Any] = {}
        self.declared_doors: list[tuple[str, str]] = []
        self.inbound_calls: list[SimpleNamespace] = []
        self.claim_calls: list[SimpleNamespace] = []
        self.react_calls: list[SimpleNamespace] = []
        self.send_receipt_calls: list[dict[str, Any]] = []
        self.reset()

    def reset(self) -> None:
        """Forget every recorded call; answer with no correlation, a recorded claim, an empty update, a receipt miss."""
        self.inbound_calls.clear()
        self.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
        self.inbound_retry_reason: str | None = None
        self.inbound_retry_field: str | None = None
        self.inbound_error: BaseException | None = None
        self.claim_calls.clear()
        self.claim_result = AnswerClaim(AnswerClaimOutcome.ANSWERED)
        self.claim_error: BaseException | None = None
        self.react_calls.clear()
        self.react_result = ReactionClaim(update={})
        self.react_error: BaseException | None = None
        self.probe_interval = 300
        self.send_receipt_calls.clear()
        self.send_receipt_result = False

    def register(self, name: str, channel: Any) -> None:
        """Record the channel under ``name``; refuse a name already registered."""
        if name in self.registered:
            raise ValueError(f"channel {name!r} is already registered")
        self.registered[name] = channel

    def declare_door(self, name: str, module: str) -> None:
        """Record the declared door."""
        self.declared_doors.append((name, module))

    def get(self, name: str) -> Any:
        """The channel registered under ``name``."""
        return self.registered[name]

    def names(self) -> list[str]:
        """The registered channel names, sorted."""
        return sorted(self.registered)

    async def record_send_receipt(
        self, channel: str, provider_message_id: str, status: Any, *, errors: Any = None
    ) -> bool:
        """Record the receipt and answer with ``send_receipt_result``."""
        self.send_receipt_calls.append(
            {"channel": channel, "provider_message_id": provider_message_id, "status": status, "errors": errors}
        )
        return self.send_receipt_result

    async def handle_inbound_answer(
        self, *, channel_id: str, correlation_key: str, answer: Any, store: Any, bridge: Any
    ) -> InboundAnswerResult:
        """Record the answer and play the ladder's set outcome."""
        self.inbound_calls.append(
            SimpleNamespace(
                channel_id=channel_id, correlation_key=correlation_key, answer=answer, store=store, bridge=bridge
            )
        )
        if self.inbound_error is not None:
            raise self.inbound_error
        if self.inbound_outcome in _RELEASING_OUTCOMES:
            await store.release_correlation(correlation_key)
        return InboundAnswerResult(
            outcome=self.inbound_outcome,
            retry_reason=self.inbound_retry_reason,
            retry_field=self.inbound_retry_field,
        )

    async def claim_answer(
        self,
        callback_url: str,
        answer: Any,
        *,
        medium_message_id: str | None,
        params: dict[str, str] | None,
        locale: str | None,
    ) -> AnswerClaim:
        """Record the claimed answer and answer with ``claim_result``."""
        self.claim_calls.append(
            SimpleNamespace(
                callback_url=callback_url,
                answer=answer,
                medium_message_id=medium_message_id,
                params=params,
                locale=locale,
            )
        )
        if self.claim_error is not None:
            raise self.claim_error
        return self.claim_result

    async def react(self, callback_url: str, event: Any, values: Any, *, locale: str | None) -> ReactionClaim:
        """Record the reaction and answer with ``react_result``."""
        self.react_calls.append(SimpleNamespace(callback_url=callback_url, event=event, values=values, locale=locale))
        if self.react_error is not None:
            raise self.react_error
        return self.react_result

    def probe_interval_seconds(self) -> int:
        """The set ``probe_interval``."""
        return self.probe_interval


class StubConversations:
    """The ``conversations`` facet a channel calls: accepts, reactions, rejections, receipts and route reads.

    Each accept is recorded in ``accept_calls`` with its required arguments and every option named in
    ``accept_options``, an option not passed recorded as ``None``; an option outside them is refused.
    It answers with ``accept_result``, or raises ``accept_error`` when it is set. Each message
    reaction is recorded in ``accept_reaction_calls`` and raises ``accept_reaction_error`` when it is
    set. Each rejection notice is recorded in ``rejected_calls``. Each delivery receipt is recorded in
    ``status_calls`` and raises ``status_error`` when it is set; otherwise it applies the receipt seam's contract to
    the ``SimpleNamespace(delivery_status, receipts)`` a test seeded in ``records`` under the
    provider message id of each message it sent: on a ``pending_delivery`` or ``provisional`` record
    a message's first receipt is kept in ``receipts`` under its id, a ``provisional`` record then
    turns ``failed`` on a failed receipt and ``delivered`` once every message it is seeded under is
    reported delivered, and any other record, or none, is left unchanged. A principal reads the
    routes a test put in ``readable_routes`` as ``(channel, our_identity, principal)``, and no other.
    """

    def __init__(self, *, accept_options: Collection[str]) -> None:
        """Start with nothing recorded and no record seeded, recording the accept options named."""
        self.accept_options = tuple(accept_options)
        self.accept_calls: list[dict[str, Any]] = []
        self.accept_reaction_calls: list[dict[str, Any]] = []
        self.status_calls: list[dict[str, Any]] = []
        self.rejected_calls: list[dict[str, Any]] = []
        self.accept_result = "msg-stub-id"
        self.accept_error: Exception | None = None
        self.accept_reaction_error: Exception | None = None
        self.status_error: Exception | None = None
        self.records: dict[str, SimpleNamespace] = {}
        self.readable_routes: set[tuple[str, str, str]] = set()

    async def accept(
        self,
        channel: str,
        our_identity: str,
        client_address: str,
        cap_key: str,
        text: str,
        provider_message_id: str,
        medium_message_id: str | None,
        reply_to_medium_message_id: str | None,
        **options: Any,
    ) -> str:
        """Record the accept and answer with ``accept_result``; refuse an option not in ``accept_options``."""
        unrecorded = sorted(options.keys() - set(self.accept_options))
        if unrecorded:
            raise TypeError(f"accept() got options this stand-in does not record: {unrecorded}")
        self.accept_calls.append(
            {
                "channel": channel,
                "our_identity": our_identity,
                "client_address": client_address,
                "cap_key": cap_key,
                "text": text,
                "provider_message_id": provider_message_id,
                "medium_message_id": medium_message_id,
                "reply_to_medium_message_id": reply_to_medium_message_id,
                **{name: options.get(name) for name in self.accept_options},
            }
        )
        if self.accept_error is not None:
            raise self.accept_error
        return self.accept_result

    async def accept_reaction(
        self, channel: str, our_identity: str, client_address: str, cap_key: str, reaction: MessageReactionIn
    ) -> None:
        """Record the message reaction."""
        self.accept_reaction_calls.append(
            {
                "channel": channel,
                "our_identity": our_identity,
                "client_address": client_address,
                "cap_key": cap_key,
                "reaction": reaction,
            }
        )
        if self.accept_reaction_error is not None:
            raise self.accept_reaction_error

    async def notify_inbound_rejected(
        self,
        *,
        channel_id: str,
        recipient: str,
        sender_identity: str | None,
        kind: str,
        reason: Any,
        locale: str | None = None,
    ) -> None:
        """Record the rejection notice."""
        self.rejected_calls.append(
            {
                "channel_id": channel_id,
                "recipient": recipient,
                "sender_identity": sender_identity,
                "kind": kind,
                "reason": reason,
                "locale": locale,
            }
        )

    async def record_delivery_status(
        self, channel: str, provider_message_id: str, status: DeliveryReceipt, *, errors: Any = None
    ) -> None:
        """Record the receipt and apply it to the seeded record under ``provider_message_id``."""
        self.status_calls.append(
            {"channel": channel, "provider_message_id": provider_message_id, "status": status, "errors": errors}
        )
        if self.status_error is not None:
            raise self.status_error
        record = self.records.get(provider_message_id)
        if record is None or record.delivery_status not in ("pending_delivery", "provisional"):
            return
        record.receipts.setdefault(provider_message_id, status.value)
        if record.delivery_status == "pending_delivery":
            return
        reported = [record.receipts.get(sent) for sent, seeded in self.records.items() if seeded is record]
        if "failed" in reported:
            record.delivery_status = "failed"
        elif None not in reported:
            record.delivery_status = "delivered"

    async def reads_route(self, channel: str, our_identity: str, *, principal: str) -> bool:
        """Whether the route is seeded in ``readable_routes`` for ``principal``."""
        return (channel, our_identity, principal) in self.readable_routes


class CorrelationStoreRedis:
    """In-memory stand-in for the async Redis string commands a channel's correlation store uses.

    ``store`` holds each key's value, ``ttls`` the seconds a write set and ``pxat`` the absolute
    expiry, in epoch milliseconds, the reply window's advance set. Each write and script run is
    appended to ``events``, which a test may share with another fake to assert the order across
    both. ``eval`` runs the Python form of a script in ``scripts``, which holds the reply window's
    advance, the pending reply's withdrawal (:meth:`release_if_interaction`) and the inbound-delivery
    scripts; a subclass adds its own store's scripts, and any other script is refused.
    """

    def __init__(self, events: list[tuple[str, str]] | None = None) -> None:
        """Start empty, appending to ``events`` when it is given."""
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.pxat: dict[str, int] = {}
        self.events = events if events is not None else []
        self.scripts: dict[str, Callable[..., Any]] = {
            _ADVANCE_REPLY_WINDOW_LUA: self._advance_reply_window,
            _RELEASE_PENDING_REPLY_FOR_LUA: self.release_if_interaction,
        }
        for script in (_CLAIM_LUA, _COMPLETE_LUA, _RELEASE_LUA):
            self.scripts[script] = self._inbound_delivery(script)

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool | None:
        """``SET`` with ``NX`` and ``EX``."""
        self.events.append(("redis_set", key))
        if nx and key in self.store:
            return None
        self.store[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def get(self, key: str) -> str | None:
        """``GET``."""
        return self.store.get(key)

    async def getdel(self, key: str) -> str | None:
        """``GETDEL``."""
        self.ttls.pop(key, None)
        self.pxat.pop(key, None)
        return self.store.pop(key, None)

    async def delete(self, key: str) -> int:
        """``DEL`` of one key; the count deleted."""
        self.ttls.pop(key, None)
        self.pxat.pop(key, None)
        return 0 if self.store.pop(key, None) is None else 1

    async def exists(self, key: str) -> int:
        """``EXISTS`` of one key."""
        return 1 if key in self.store else 0

    async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
        """Run the Python form of ``script``; refuse a script ``scripts`` does not hold."""
        run = self.scripts.get(script)
        if run is None:
            raise AssertionError(f"{type(self).__name__}.eval was handed an unknown script: {script!r}")
        result = run(numkeys, *keys_and_args)
        return await result if inspect.isawaitable(result) else result

    async def release_if_interaction(self, numkeys: int, *keys_and_args: Any) -> int:
        """Delete the key when the JSON record stored under it names the interaction given; the count deleted."""
        self.events.append(("redis_eval", keys_and_args[0]))
        (key,), (interaction_id,) = keys_and_args[:numkeys], keys_and_args[numkeys:]
        raw = self.store.get(key)
        if raw is None or json.loads(raw).get("interaction_id") != interaction_id:
            return 0
        return await self.delete(key)

    def _inbound_delivery(self, script: str) -> Callable[..., int]:
        def run(numkeys: int, *keys_and_args: Any) -> int:
            self.events.append(("redis_eval", keys_and_args[0]))
            (key,), args = keys_and_args[:numkeys], keys_and_args[numkeys:]
            return run_inbound_delivery_script(script, self.store, self.ttls, key, args)

        return run

    def _advance_reply_window(self, numkeys: int, *keys_and_args: Any) -> int:
        self.events.append(("redis_eval", keys_and_args[0]))
        (key,), (opened_at_ms, window_ms, now_ms) = keys_and_args[:numkeys], keys_and_args[numkeys:]
        closes_at = int(opened_at_ms) + int(window_ms)
        if closes_at <= int(now_ms):
            return 0
        stored = self.store.get(key)
        if stored is not None and int(stored) >= closes_at:
            return 0
        self.store[key] = str(closes_at)
        self.ttls.pop(key, None)
        self.pxat[key] = closes_at
        return 1


def run_inbound_delivery_script(
    script: str, store: dict[str, str], ttls: dict[str, Any], key: str, args: Sequence[Any]
) -> int:
    """Run the inbound-delivery ``script`` on ``key`` of ``store`` and ``ttls`` with ``args``; its reply.

    A claim takes the lease when the key is free (``1``), answers ``0`` when the delivery is done
    and ``-1`` when another claim holds it; a complete swaps the held token for the done mark
    (``1``, else ``0``); a release deletes the key while it holds the token (``1``, else ``0``).
    Any other script is refused.
    """
    held = store.get(key)
    if script == _CLAIM_LUA:
        token, lease_seconds, done = args
        if held is None:
            store[key], ttls[key] = token, int(lease_seconds)
            return 1
        return 0 if held == done else -1
    if script == _COMPLETE_LUA:
        token, window_seconds, done = args
        if held != token:
            return 0
        store[key], ttls[key] = done, int(window_seconds)
        return 1
    if script == _RELEASE_LUA:
        if held != args[0]:
            return 0
        del store[key]
        ttls.pop(key, None)
        return 1
    raise AssertionError(f"not an inbound-delivery script: {script!r}")
