"""Bind a light stub app before the plugin is imported.

``register``/``inbound`` register on ``tai42_app`` at import time and the send
paths reach clients via ``tai42_app.clients.client_ctx``; a stub bound here (at
collection, before any test imports the plugin) satisfies all three.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import time
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from redis.exceptions import LockNotOwnedError
from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDelivery, InboundAnswerOutcome, InboundAnswerResult
from tai42_contract.interactions import FormReactionEvent, FormShapeError, QuestionFormat
from tai42_kit.clients.impl.http import HttpxClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.settings import reset_all_settings

from tai42_channel_whatsapp.correlation import reserve_pending
from tai42_channel_whatsapp.flows_components import payload_labels


class _ClientCtx:
    def __init__(self, client: Any) -> None:
        self._client = client

    async def __aenter__(self) -> Any:
        return self._client

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _StubClients:
    def __init__(self) -> None:
        self.by_class: dict[type, Any] = {}
        self.ctx_kwargs: list[dict[str, Any]] = []

    def client_ctx(self, client_cls: type, settings: Any = None, **kwargs: Any) -> _ClientCtx:
        self.ctx_kwargs.append({"client_cls": client_cls, "settings": settings, **kwargs})
        if client_cls not in self.by_class:
            raise RuntimeError(f"test must set a stub client for {client_cls.__name__}")
        return _ClientCtx(self.by_class[client_cls])


class _StubChannels:
    """Records channel registrations and door declarations and stands in for the shared inbound-answer ladder the
    real skeleton exposes on ``app.channels`` — the plugin's test venv cannot import
    the skeleton, so the ladder is faked at this contract seam. A test sets the outcome
    (or an error) and reads back the recorded call (including ``bridge.owns_retry_notice``)."""

    def __init__(self) -> None:
        self.registered: dict[str, Any] = {}
        self.declared_doors: list[tuple[str, str]] = []
        self.inbound_calls: list[SimpleNamespace] = []
        self.inbound_outcome: InboundAnswerOutcome = InboundAnswerOutcome.NO_CORRELATION
        self.inbound_retry_reason: str | None = None
        self.inbound_retry_field: str | None = None
        self.inbound_error: BaseException | None = None
        # The tier-2 send-receipt seam: records calls and replays a hit/miss.
        self.send_receipt_calls: list[dict[str, Any]] = []
        self.send_receipt_result: bool = False

    def register(self, name: str, channel: Any) -> None:
        if name in self.registered:
            raise ValueError(f"channel {name!r} already registered")
        self.registered[name] = channel

    def declare_door(self, name: str, module: str) -> None:
        self.declared_doors.append((name, module))

    async def record_send_receipt(
        self, channel: str, provider_message_id: str, status: Any, *, errors: Any = None
    ) -> bool:
        self.send_receipt_calls.append(
            {"channel": channel, "provider_message_id": provider_message_id, "status": status, "errors": errors}
        )
        return self.send_receipt_result

    async def handle_inbound_answer(
        self, *, channel_id: str, correlation_key: str, answer: Any, store: Any, bridge: Any
    ) -> InboundAnswerResult:
        self.inbound_calls.append(
            SimpleNamespace(
                channel_id=channel_id, correlation_key=correlation_key, answer=answer, store=store, bridge=bridge
            )
        )
        if self.inbound_error is not None:
            raise self.inbound_error
        # Mirror the real ladder's ONE store side-effect so store-state assertions
        # (pending consumed vs kept) hold in the plugin suite: a terminal outcome
        # releases the reservation via the port, a kept/miss one leaves it untouched.
        # The forward/notice/bridge policy itself is the core ladder's own test.
        if self.inbound_outcome in (InboundAnswerOutcome.FORWARDED, InboundAnswerOutcome.BRIDGED):
            await store.release_correlation(correlation_key)
        return InboundAnswerResult(
            outcome=self.inbound_outcome,
            retry_reason=self.inbound_retry_reason,
            retry_field=self.inbound_retry_field,
        )


class _StubHttp:
    def __init__(self) -> None:
        self.routes: list[SimpleNamespace] = []

    def custom_route(
        self,
        path: str,
        methods: list[str],
        name: str | None = None,
        include_in_schema: bool = True,
        *,
        door: str,
        summary: str,
        tags: list[str],
        response_model: Any,
        request_model: Any = None,
        query_model: Any = None,
        authed: bool | None = None,
        destructive: bool = False,
        action: str | None = None,
        declared: Any = None,
        no_body_reason: str | None = None,
        enveloped: bool = True,
        success_media_types: Any = None,
    ) -> Callable[[Any], Any]:
        def decorator(fn: Any) -> Any:
            self.routes.append(
                SimpleNamespace(
                    path=path,
                    door=door,
                    methods=methods,
                    authed=authed,
                    action=action,
                    request_model=request_model,
                    response_model=response_model,
                    summary=summary,
                    tags=tags,
                    success_media_types=success_media_types,
                    handler=fn,
                )
            )
            return fn

        return decorator


class _StubConversations:
    """Records ``accept`` / ``record_delivery_status`` / ``send_recorded`` calls and replays a
    queued result or raises a queued exception, so bridge-branch tests assert the exact
    facet args and drive the route/overflow/unknown-id outcomes. ``send_recorded`` runs the
    plugin's send and records the call beside the outcome it returned (or the error it raised)."""

    def __init__(self) -> None:
        self.accept_calls: list[dict[str, Any]] = []
        self.send_recorded_calls: list[dict[str, Any]] = []
        self.status_calls: list[dict[str, Any]] = []
        self.rejected_calls: list[dict[str, Any]] = []
        self.accept_result: str = "msg-stub-id"
        self.accept_error: Exception | None = None
        self.status_error: Exception | None = None
        # Records a receipt-race test seeds, keyed by the outbound ``wamid``. Each is a
        # ``SimpleNamespace(delivery_status, pending_receipt)`` and ``record_delivery_status``
        # applies the skeleton receipt seam's contract against it: a receipt on a
        # ``pending_delivery`` record is PARKED (staged on ``pending_receipt``, acked, never
        # raised), one on a ``provisional`` record applies the terminal, one on an
        # already-terminal record is a benign acked no-op — so a door test asserts the parked
        # receipt through the record the door never touches directly.
        self.records: dict[str, SimpleNamespace] = {}
        # Every ``await_delivery`` call is kept on ``await_delivery_calls`` as ``(channel,
        # provider_message_id)`` and lands as ``("await_delivery", provider_message_id)`` on ``events``;
        # the ``fake_httpx`` fixture shares its own log here so a test asserts the hold sits between two
        # sends. ``await_delivery_error`` raises in place of a FAILED receipt.
        self.await_delivery_calls: list[tuple[str, str]] = []
        self.events: list[tuple[str, str]] = []
        self.await_delivery_error: Exception | None = None

    async def await_delivery(self, channel: str, provider_message_id: str) -> None:
        self.await_delivery_calls.append((channel, provider_message_id))
        self.events.append(("await_delivery", provider_message_id))
        if self.await_delivery_error is not None:
            raise self.await_delivery_error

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
        params: dict[str, str] | None = None,
        form: dict[str, Any] | None = None,
        attachments: list[Any] | None = None,
        location: Any = None,
        form_tag: str | None = None,
    ) -> str:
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
                "params": params,
                "form": form,
                "attachments": attachments,
                "location": location,
                "form_tag": form_tag,
            }
        )
        if self.accept_error is not None:
            raise self.accept_error
        return self.accept_result

    async def send_recorded(
        self,
        *,
        channel: str,
        our_identity: str,
        client_address: str,
        content: Any,
        send: Callable[[], Awaitable[Any]],
    ) -> Any:
        call: dict[str, Any] = {
            "channel": channel,
            "our_identity": our_identity,
            "client_address": client_address,
            "content": content,
        }
        self.send_recorded_calls.append(call)
        try:
            call["outcome"] = await send()
        except Exception as exc:
            call["error"] = exc
            raise
        return call["outcome"]

    async def notify_inbound_rejected(
        self, *, channel_id: str, recipient: str, sender_identity: str | None, kind: str, reason: Any
    ) -> None:
        self.rejected_calls.append(
            {
                "channel_id": channel_id,
                "recipient": recipient,
                "sender_identity": sender_identity,
                "kind": kind,
                "reason": reason,
            }
        )

    async def record_delivery_status(
        self, channel: str, provider_message_id: str, status: Any, *, errors: Any = None
    ) -> None:
        self.status_calls.append(
            {"channel": channel, "provider_message_id": provider_message_id, "status": status, "errors": errors}
        )
        if self.status_error is not None:
            raise self.status_error
        record = self.records.get(provider_message_id)
        if record is None:
            return
        target = status.value
        if record.delivery_status == "pending_delivery":
            record.pending_receipt = target
        elif record.delivery_status == "provisional":
            record.delivery_status = target
            record.pending_receipt = None


class _StubMedia:
    """Stands in for the skeleton's ``app.media`` served-media facet.

    The plugin's test venv cannot import the skeleton, so the media seam is faked at this
    contract seam. For ingestion a test sets ``ingest_result`` (an :class:`IngestedMedia`) or
    ``ingest_error`` (a ``MediaError`` subclass to raise) and reads back the recorded
    ``ingest_calls`` — including the ``source`` byte stream — to assert what the channel handed
    the seam. For reads a test sets ``read_result`` (a :class:`StoredMedia`) or ``read_error`` and
    reads back ``read_calls``, one ``(media_id, max_bytes)`` pair per read."""

    def __init__(self) -> None:
        self.ingest_calls: list[dict[str, Any]] = []
        self.ingest_result: Any = None
        self.ingest_error: Exception | None = None
        self.read_calls: list[tuple[str, int]] = []
        self.read_result: Any = None
        self.read_error: Exception | None = None

    async def read_media(self, media_id: str, *, max_bytes: int) -> Any:
        self.read_calls.append((media_id, max_bytes))
        if self.read_error is not None:
            raise self.read_error
        return self.read_result

    async def ingest_media(
        self,
        *,
        source: Any,
        kind_hint: Any,
        declared_mime: str | None,
        filename: str | None,
        declared_size: int | None,
        origin: Any,
    ) -> Any:
        self.ingest_calls.append(
            {
                "source": source,
                "kind_hint": kind_hint,
                "declared_mime": declared_mime,
                "filename": filename,
                "declared_size": declared_size,
                "origin": origin,
            }
        )
        if self.ingest_error is not None:
            raise self.ingest_error
        return self.ingest_result


class _StubInteractions:
    """Stands in for ``app.interactions`` — the plugin's test venv cannot import the skeleton,
    so the one reaction chokepoint (``react``) and the one form-shape check (``form_shape_errors``)
    are faked at this contract seam. A test queues an update to return (``react_result``) or an
    exception to raise (``react_error``) and reads back the recorded ``react_calls``
    (``interaction_id``/``event``/``partial_values``); it queues the shape errors to report
    (``shape_errors``, narrowed to the asked ``fields``) and reads back ``shape_calls``."""

    def __init__(self) -> None:
        self.react_calls: list[dict[str, Any]] = []
        self.react_result: dict[str, Any] = {}
        self.react_error: BaseException | None = None
        self.shape_calls: list[dict[str, Any]] = []
        self.shape_errors: list[FormShapeError] = []

    def form_shape_errors(
        self,
        question: QuestionFormat,
        values: Mapping[str, Any],
        *,
        fields: Collection[str] | None = None,
        partial: bool = False,
    ) -> list[FormShapeError]:
        self.shape_calls.append(
            {
                "question": question,
                "values": dict(values),
                "fields": None if fields is None else list(fields),
                "partial": partial,
            }
        )
        return [error for error in self.shape_errors if fields is None or error.field in fields]

    async def react(
        self, interaction_id: str, event: FormReactionEvent, partial_values: dict[str, Any]
    ) -> dict[str, Any]:
        self.react_calls.append({"interaction_id": interaction_id, "event": event, "partial_values": partial_values})
        if self.react_error is not None:
            raise self.react_error
        return self.react_result


class _StubApp:
    def __init__(self) -> None:
        self.channels = _StubChannels()
        self.clients = _StubClients()
        self.http = _StubHttp()
        self.conversations = _StubConversations()
        self.media = _StubMedia()
        self.interactions = _StubInteractions()


_stub_app = _StubApp()
tai42_app.bind(_stub_app)


class FakeHttpx:
    """Records every ``post`` call and replays queued responses (or raises queued exceptions).

    The mark-as-read + typing-indicator send (body carries ``status == "read"``)
    is a distinct Meta call answering ``{"success": true}`` with no
    ``messages[].id``; it is recorded in ``typing_calls`` and answered from
    ``typing_response`` (a canned 200 ack unless a test overrides it), keeping the
    ``responses`` queue aligned to the message-send/forward calls under test.
    """

    def __init__(self, events: list[tuple[str, str]] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.typing_calls: list[dict[str, Any]] = []
        self.responses: list[httpx.Response | Exception] = []
        # The inbound media-metadata lookup (``media_download.fetch_media_metadata``) is a GET; its
        # calls and queued responses ride their own channels so they never disturb the
        # message-send POST queue under test.
        self.get_calls: list[dict[str, Any]] = []
        self.get_responses: list[httpx.Response | Exception] = []
        # Override to exercise the typing-signal failure law (e.g. a 5xx that
        # `send_request` classifies into ChannelDeliveryError, or a raised transport error).
        self.typing_response: httpx.Response | Exception | None = None
        self.events = events if events is not None else []

    async def get(
        self, url: str, *, params: dict[str, str] | None = None, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        self.events.append(("http_get", url))
        self.get_calls.append({"url": url, "params": params, "headers": headers})
        if not self.get_responses:
            raise AssertionError("FakeHttpx: no queued response for get")
        item = self.get_responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def post(
        self,
        url: str,
        *,
        data: dict[str, str] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        auth: tuple[str, str] | None = None,
    ) -> httpx.Response:
        if isinstance(json, dict) and json.get("status") == "read":
            self.typing_calls.append({"url": url, "data": data, "json": json, "headers": headers, "auth": auth})
            if isinstance(self.typing_response, Exception):
                raise self.typing_response
            if self.typing_response is not None:
                return self.typing_response
            return httpx.Response(200, json={"success": True}, request=httpx.Request("POST", url))
        self.events.append(("http_post", url))
        self.calls.append({"url": url, "data": data, "json": json, "headers": headers, "auth": auth})
        return self._reply("post")

    async def delete(self, url: str, *, headers: dict[str, str] | None = None) -> httpx.Response:
        self.events.append(("http_delete", url))
        self.calls.append({"url": url, "data": None, "json": None, "headers": headers, "auth": None})
        return self._reply("delete")

    def _reply(self, verb: str) -> httpx.Response:
        if not self.responses:
            raise AssertionError(f"FakeHttpx: no queued response for {verb}")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeRedisLock:
    """In-memory stand-in for redis-py's ``Lock``: one ``asyncio.Lock`` per lock name.

    ``acquire`` yields to the loop once, then waits up to ``blocking_timeout`` for the
    name's mutex and answers ``False`` when it cannot get it, as redis-py's does.
    ``release`` raises ``LockNotOwnedError`` while the owning fake's ``lock_expired``
    flag is set, the way redis-py's does once the lock's TTL ran out before release. The
    owning fake's ``lock_acquire_error`` / ``lock_release_error`` make either step raise.
    """

    def __init__(self, owner: FakeRedis, name: str, timeout: float | None, blocking_timeout: float | None) -> None:
        self._owner = owner
        self.name = name
        self.timeout = timeout
        self.blocking_timeout = blocking_timeout

    async def acquire(self) -> bool:
        await asyncio.sleep(0)
        if self._owner.lock_acquire_error is not None:
            raise self._owner.lock_acquire_error
        mutex = self._owner.lock_mutexes.setdefault(self.name, asyncio.Lock())
        try:
            await asyncio.wait_for(mutex.acquire(), timeout=self.blocking_timeout)
        except TimeoutError:
            return False
        self._owner.events.append(("redis_lock", self.name))
        return True

    async def release(self) -> None:
        self._owner.events.append(("redis_unlock", self.name))
        self._owner.lock_mutexes[self.name].release()
        if self._owner.lock_expired:
            raise LockNotOwnedError("Cannot release a lock that's no longer owned")
        if self._owner.lock_release_error is not None:
            raise self._owner.lock_release_error


class FakeRedis:
    """In-memory stand-in for the async redis commands the correlation store uses."""

    def __init__(self, events: list[tuple[str, str]] | None = None) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        # Absolute expiry in epoch milliseconds, for a key written with ``PXAT``.
        self.pxat: dict[str, int] = {}
        self.events = events if events is not None else []
        self.lock_mutexes: dict[str, asyncio.Lock] = {}
        self.locks: list[FakeRedisLock] = []
        # Set by a test to make every lock release answer as an expired lock does.
        self.lock_expired = False
        self.lock_acquire_error: Exception | None = None
        self.lock_release_error: Exception | None = None

    def lock(
        self,
        name: str,
        timeout: float | None = None,
        sleep: float = 0.1,
        blocking: bool = True,
        blocking_timeout: float | None = None,
        lock_class: Any = None,
        thread_local: bool = True,
    ) -> FakeRedisLock:
        lock = FakeRedisLock(self, name, timeout, blocking_timeout)
        self.locks.append(lock)
        return lock

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool | None:
        self.events.append(("redis_set", key))
        if nx and key in self.store:
            return None
        self.store[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def getdel(self, key: str) -> str | None:
        self.ttls.pop(key, None)
        self.pxat.pop(key, None)
        return self.store.pop(key, None)

    async def delete(self, key: str) -> int:
        self.ttls.pop(key, None)
        self.pxat.pop(key, None)
        return 0 if self.store.pop(key, None) is None else 1

    async def exists(self, key: str) -> int:
        return 1 if key in self.store else 0

    async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> int:
        """Run the Lua scripts the correlation store sends, in Python; refuse any other script."""
        from tai42_kit.conversations.inbound_delivery import _CLAIM_LUA, _COMPLETE_LUA, _RELEASE_LUA
        from tai42_kit.conversations.reply_window import _ADVANCE_REPLY_WINDOW_LUA

        from tai42_channel_whatsapp.correlation import _RELEASE_PENDING_FOR_LUA

        if script in (_CLAIM_LUA, _COMPLETE_LUA, _RELEASE_LUA):
            return await self._inbound_delivery(script, numkeys, *keys_and_args)
        if script == _ADVANCE_REPLY_WINDOW_LUA:
            return self._advance_reply_window(numkeys, *keys_and_args)
        if script != _RELEASE_PENDING_FOR_LUA:
            raise AssertionError(f"FakeRedis.eval was handed an unknown script: {script!r}")
        self.events.append(("redis_eval", keys_and_args[0]))
        (key,), (interaction_id,) = keys_and_args[:numkeys], keys_and_args[numkeys:]
        raw = self.store.get(key)
        if raw is None or json.loads(raw).get("interaction_id") != interaction_id:
            return 0
        return await self.delete(key)

    async def _inbound_delivery(self, script: str, numkeys: int, *keys_and_args: Any) -> int:
        """The kit's inbound-delivery scripts: claim (lease or done), complete, release (compare-and-delete)."""
        from tai42_kit.conversations.inbound_delivery import _CLAIM_LUA, _COMPLETE_LUA

        self.events.append(("redis_eval", keys_and_args[0]))
        (key,), args = keys_and_args[:numkeys], keys_and_args[numkeys:]
        held = self.store.get(key)
        if script == _CLAIM_LUA:
            token, lease_seconds, done = args
            if held is None:
                self.store[key], self.ttls[key] = token, int(lease_seconds)
                return 1
            return 0 if held == done else -1
        if script == _COMPLETE_LUA:
            token, window_seconds, done = args
            if held != token:
                return 0
            self.store[key], self.ttls[key] = done, int(window_seconds)
            return 1
        return await self.delete(key) if held == args[0] else 0

    def _advance_reply_window(self, numkeys: int, *keys_and_args: Any) -> int:
        """The kit's reply-window advance: write ``opened_at + window`` as value and ``PXAT``, never lower."""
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


@pytest.fixture
def stub_app() -> Iterator[_StubApp]:
    channels = _stub_app.channels
    _reset_channels(channels)
    yield _stub_app
    _stub_app.clients.by_class.clear()
    _stub_app.clients.ctx_kwargs.clear()
    _stub_app.conversations = _StubConversations()
    _stub_app.media = _StubMedia()
    _stub_app.interactions = _StubInteractions()
    _reset_channels(channels)


def _reset_channels(channels: _StubChannels) -> None:
    channels.inbound_calls.clear()
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    channels.inbound_retry_reason = None
    channels.inbound_retry_field = None
    channels.inbound_error = None
    channels.send_receipt_calls.clear()
    channels.send_receipt_result = False


@pytest.fixture
def channels(stub_app: _StubApp) -> _StubChannels:
    return stub_app.channels


_ENV_VARS = (
    "CHANNEL_WHATSAPP_ACCESS_TOKEN",
    "CHANNEL_WHATSAPP_APP_SECRET",
    "CHANNEL_WHATSAPP_VERIFY_TOKEN",
    "CHANNEL_WHATSAPP_API_BASE_URL",
    "CHANNEL_WHATSAPP_DEFAULT_PHONE_NUMBER_ID",
    "CHANNEL_WHATSAPP_ALLOWED_RECIPIENTS",
    "CHANNEL_WHATSAPP_REDIS_URL",
    "CHANNEL_WHATSAPP_HTTP_TIMEOUT_SECONDS",
    "CHANNEL_WHATSAPP_DEDUPE_TTL",
)

# Test fixtures shared across suites.
APP_SECRET = "test-app-secret"
VERIFY_TOKEN = "test-verify-token"
PHONE_NUMBER_ID = "10000000000001"
WA_ID = "15559990001"
ALLOWED_A = "15551230001"
ALLOWED_B = "15551230002"


@pytest.fixture
def whatsapp_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("CHANNEL_WHATSAPP_ACCESS_TOKEN", "test-access-token")
    monkeypatch.setenv("CHANNEL_WHATSAPP_APP_SECRET", APP_SECRET)
    monkeypatch.setenv("CHANNEL_WHATSAPP_VERIFY_TOKEN", VERIFY_TOKEN)
    monkeypatch.setenv("CHANNEL_WHATSAPP_DEFAULT_PHONE_NUMBER_ID", PHONE_NUMBER_ID)
    monkeypatch.setenv("CHANNEL_WHATSAPP_ALLOWED_RECIPIENTS", f"{ALLOWED_A},{ALLOWED_B}")
    monkeypatch.setenv("CHANNEL_WHATSAPP_REDIS_URL", "redis://test/0")
    # The cached settings singletons must never leak a previous test's env.
    reset_all_settings()
    yield
    reset_all_settings()


@pytest.fixture
def no_whatsapp_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No ``CHANNEL_WHATSAPP_*`` env at all, settings caches reset before and
    after — the unconfigured/fail-closed branches."""
    for var in _ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    reset_all_settings()
    try:
        yield
    finally:
        reset_all_settings()


@pytest.fixture
def fake_httpx(stub_app: _StubApp) -> FakeHttpx:
    fake = FakeHttpx()
    stub_app.clients.by_class[HttpxClient] = fake
    stub_app.conversations.events = fake.events
    return fake


@pytest.fixture
def fake_redis(stub_app: _StubApp, fake_httpx: FakeHttpx) -> FakeRedis:
    # Share one event log with the HTTP fake so ordering across the two
    # backends (reserve-before-send) is assertable.
    fake = FakeRedis(events=fake_httpx.events)
    stub_app.clients.by_class[RedisClient] = fake
    return fake


# The smallest bytes each drawable picture format starts with.
PICTURE_JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-body" * 4
PICTURE_PNG = b"\x89PNG\r\n\x1a\n" + b"png-body" * 4


class FakePictureFetch:
    """Stands in for the kit's ``fetch_media`` where form pictures are fetched.

    Serves ``served[url]`` (a JPEG by default) or raises ``faults[url]``; a link in ``stalled`` never
    answers until its fetch is cancelled, which ``cancelled`` records. Records each call and the most
    fetches ever in flight at once.
    """

    def __init__(self) -> None:
        self.served: dict[str, bytes] = {}
        self.faults: dict[str, BaseException] = {}
        self.stalled: set[str] = set()
        self.cancelled: list[str] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.in_flight = 0
        self.most_in_flight = 0

    async def __call__(self, url: str, **kwargs: Any) -> tuple[bytes, str | None]:
        self.calls.append((url, kwargs))
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            if url in self.stalled:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.cancelled.append(url)
                    raise
            await asyncio.sleep(0.01)
            if url in self.faults:
                raise self.faults[url]
            return self.served.get(url, PICTURE_JPEG), "image/jpeg"
        finally:
            self.in_flight -= 1


@pytest.fixture
def picture_fetch(monkeypatch: pytest.MonkeyPatch) -> FakePictureFetch:
    from tai42_channel_whatsapp import flow_pictures

    fake = FakePictureFetch()
    monkeypatch.setattr(flow_pictures, "fetch_media", fake)
    return fake


@pytest.fixture
def picture_fetch_limit(monkeypatch: pytest.MonkeyPatch) -> float:
    """A short total time limit on one form picture fetch; the seconds it is set to."""
    from tai42_channel_whatsapp import flow_pictures

    monkeypatch.setattr(flow_pictures, "_PICTURE_FETCH_SECONDS", 0.2)
    return 0.2


def make_delivery(**overrides: Any) -> ChannelDelivery:
    """A valid ``ChannelDelivery`` with a tz-aware deadline a few minutes ahead."""
    fields: dict[str, Any] = {
        "interaction_id": "int-1",
        "recipient": ALLOWED_A,
        "question": "Deploy to prod?",
        "answer_format": "text",
        "options": None,
        "callback_url": "https://app.example/api/interactions/callback/ticket-1",
        "timeout_at": datetime.now(UTC) + timedelta(minutes=5),
        "sensitive": False,
    }
    fields.update(overrides)
    return ChannelDelivery(**fields)


def compute_signature(body: bytes, secret: str = APP_SECRET) -> str:
    """Meta's documented X-Hub-Signature-256: ``sha256=`` + hex(HMAC-SHA256(secret, raw body))."""
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


# ``message_payload``'s default: stamp the message with the current second.
_NOW_TIMESTAMP: Any = object()


def message_payload(
    *,
    wamid: str = "wamid.TESTID",
    phone_number_id: str = PHONE_NUMBER_ID,
    wa_id: str = WA_ID,
    text: str = "yes please",
    msg_type: str = "text",
    timestamp: Any = _NOW_TIMESTAMP,
) -> dict[str, Any]:
    """A minimal inbound-message webhook envelope (entry → changes → value).

    ``timestamp`` is the vendor's unix-seconds string, the current second by default; ``None``
    leaves the field out, and any other value is carried as given.
    """
    message: dict[str, Any] = {"id": wamid, "from": wa_id, "type": msg_type}
    if timestamp is _NOW_TIMESTAMP:
        message["timestamp"] = str(int(time.time()))
    elif timestamp is not None:
        message["timestamp"] = timestamp
    if msg_type == "text":
        message["text"] = {"body": text}
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA_ID",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"display_phone_number": "15551112222", "phone_number_id": phone_number_id},
                            "messages": [message],
                        },
                    }
                ],
            }
        ],
    }


def status_payload(*, wamid: str = "wamid.OUTBOUND", state: str = "delivered") -> dict[str, Any]:
    """A minimal delivery-status webhook envelope (entry → changes → value.statuses)."""
    status: dict[str, Any] = {"id": wamid, "status": state, "recipient_id": WA_ID}
    if state == "failed":
        status["errors"] = [{"code": 131047, "title": "Re-engagement message"}]
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA_ID",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"display_phone_number": "15551112222", "phone_number_id": PHONE_NUMBER_ID},
                            "statuses": [status],
                        },
                    }
                ],
            }
        ],
    }


def build_request(
    *,
    method: str = "POST",
    path: str = "/api/channels/whatsapp/inbound",
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    query: bytes = b"",
    chunks: list[bytes] | None = None,
) -> Request:
    """A Starlette ``Request`` over a minimal ASGI scope with a streamed body.

    ``chunks`` overrides the single-message body stream (for the bounded-read
    test, which needs the body delivered in pieces).
    """
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query,
        "scheme": "https",
        "server": ("app-internal", 8000),
        "client": ("203.0.113.7", 4711),
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()],
    }
    messages = [{"type": "http.request", "body": part, "more_body": True} for part in (chunks or [body])]
    messages[-1]["more_body"] = False
    queue = list(messages)

    async def receive() -> dict[str, Any]:
        return queue.pop(0)

    return Request(scope, receive)


def signed_request(
    payload: dict[str, Any],
    *,
    secret: str = APP_SECRET,
    signature: str | None = None,
    omit_signature: bool = False,
) -> Request:
    """A validly-signed inbound POST as Meta would send it. The signature is the
    HMAC-SHA256 of the RAW JSON body; ``signature`` substitutes a precomputed
    value and ``omit_signature`` drops the header entirely."""
    body = json.dumps(payload).encode("utf-8")
    headers = {"host": "public.example", "content-type": "application/json"}
    if not omit_signature:
        headers["x-hub-signature-256"] = signature if signature is not None else compute_signature(body, secret)
    return build_request(method="POST", body=body, headers=headers)


def verify_request(
    *, mode: str = "subscribe", token: str = VERIFY_TOKEN, challenge: str | None = "CHALLENGE"
) -> Request:
    """Meta's GET verification handshake with the given hub.* query params."""
    params = [f"hub.mode={mode}", f"hub.verify_token={token}"]
    if challenge is not None:
        params.append(f"hub.challenge={challenge}")
    query = "&".join(params).encode("ascii")
    return build_request(method="GET", headers={"host": "public.example"}, query=query)


def response(
    status_code: int, *, json: Any = None, text: str | None = None, headers: dict[str, str] | None = None
) -> httpx.Response:
    """A real ``httpx.Response`` (with a request attached) for the fake client queues."""
    kwargs: dict[str, Any] = {"request": httpx.Request("POST", "https://queued.example/")}
    if json is not None:
        kwargs["json"] = json
    if text is not None:
        kwargs["text"] = text
    if headers is not None:
        kwargs["headers"] = headers
    return httpx.Response(status_code, **kwargs)


# --- Inbound webhook fixtures + payload helpers (shared across the split suites) ----

_PATH = "/inbound"
_WAMID = "wamid.TESTID"
_CALLBACK = "https://app.example/api/interactions/callback/ticket-1"
_SEEN_KEY = f"channel:whatsapp:seen:{_WAMID}"
_PENDING_KEY = f"channel:whatsapp:pending:{PHONE_NUMBER_ID}:{WA_ID}"
_CONTACT_KEY = f"channel:whatsapp:known-contact:{PHONE_NUMBER_ID}:{WA_ID}"
_REPLY_WINDOW_KEY = f"channel:whatsapp:reply-window:{PHONE_NUMBER_ID}:{WA_ID}"

_FORM_SCHEMA = {
    "type": "object",
    "properties": {
        "note": {"type": "string"},
        "qty": {"type": "integer"},
        "amount": {"type": "number"},
        "agree": {"type": "boolean"},
    },
    "required": ["note"],
}

_FORM_QUESTION = "Deploy to prod?"


@pytest.fixture
def handler(stub_app: _StubApp) -> Callable[..., Awaitable[Response]]:
    routes = [route for route in stub_app.http.routes if route.path == _PATH]
    assert len(routes) == 1
    route = routes[0]
    assert route.methods == ["GET", "POST"]
    assert route.authed is None
    return route.handler


async def _pending_intact(fake_redis: FakeRedis) -> bool:
    return _PENDING_KEY in fake_redis.store


async def _seed_pending(callback_url: str = _CALLBACK) -> None:
    delivery = make_delivery(callback_url=callback_url)
    await reserve_pending(
        PHONE_NUMBER_ID, WA_ID, delivery.callback_url, delivery.timeout_at, interaction_id=delivery.interaction_id
    )


async def _seed_pending_select(
    options: list[str], interaction_id: str = "int-1", callback_url: str = _CALLBACK
) -> None:
    delivery = make_delivery(callback_url=callback_url)
    await reserve_pending(
        PHONE_NUMBER_ID,
        WA_ID,
        delivery.callback_url,
        delivery.timeout_at,
        options=options,
        interaction_id=interaction_id,
    )


async def _seed_pending_form(
    interaction_id: str = "int-1", callback_url: str = _CALLBACK, question: str = _FORM_QUESTION
) -> None:
    delivery = make_delivery(callback_url=callback_url, question=question)
    await reserve_pending(
        PHONE_NUMBER_ID,
        WA_ID,
        delivery.callback_url,
        delivery.timeout_at,
        interaction_id=interaction_id,
        schema=_FORM_SCHEMA,
        question=delivery.question,
        form_names={label: key for key, label in payload_labels(_FORM_SCHEMA["properties"]).items()},
    )


def interactive_payload(
    *,
    wamid: str = _WAMID,
    phone_number_id: str = PHONE_NUMBER_ID,
    wa_id: str = WA_ID,
    reply_type: str = "button_reply",
    reply_id: str = "int-1:0",
    title: str = "staging",
    description: str | None = None,
    interactive: dict | None = None,
) -> dict:
    """A signed-inbound envelope carrying one interactive (button/list) reply.

    ``interactive`` overrides the whole interactive object (for malformed-shape
    tests); otherwise a ``{reply_type: {id, title[, description]}}`` is built.
    """
    if interactive is None:
        reply: dict = {"id": reply_id, "title": title}
        if description is not None:
            reply["description"] = description
        interactive = {"type": reply_type, reply_type: reply}
    message = {"id": wamid, "from": wa_id, "type": "interactive", "interactive": interactive}
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA_ID",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"display_phone_number": "15551112222", "phone_number_id": phone_number_id},
                            "messages": [message],
                        },
                    }
                ],
            }
        ],
    }


def form_reply_payload(response: dict, *, wamid: str = _WAMID, wa_id: str = WA_ID) -> dict:
    """A signed-inbound envelope carrying one completed Flow form (``nfm_reply``);
    ``response`` is serialized into ``response_json`` exactly as Meta delivers it."""
    interactive = {"type": "nfm_reply", "nfm_reply": {"response_json": json.dumps(response)}}
    message = {"id": wamid, "from": wa_id, "type": "interactive", "interactive": interactive}
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA_ID",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"display_phone_number": "15551112222", "phone_number_id": PHONE_NUMBER_ID},
                            "messages": [message],
                        },
                    }
                ],
            }
        ],
    }


def _params_envelope(message: dict, *, phone_number_id: str = PHONE_NUMBER_ID) -> dict:
    """A signed-inbound envelope carrying one arbitrary message object — for the message
    shapes (``button`` type, ``referral``, ``context``, ``errors``) the shared
    ``message_payload``/``interactive_payload`` helpers do not build."""
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA_ID",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"display_phone_number": "15551112222", "phone_number_id": phone_number_id},
                            "messages": [message],
                        },
                    }
                ],
            }
        ],
    }


# --- Outbound send helpers (shared across the channel split suites) ----------------

_MESSAGES_URL = f"https://graph.facebook.com/v23.0/{PHONE_NUMBER_ID}/messages"
_UNLISTED = "15559999999"


def _accepted(wamid: str = "wamid.OUT", wa_id: str = ALLOWED_A) -> httpx.Response:
    """A Cloud-API accept carrying one message id and the recipient's ``wa_id``."""
    return response(200, json={"contacts": [{"input": wa_id, "wa_id": wa_id}], "messages": [{"id": wamid}]})


# --- WhatsApp Flow lifecycle helpers (shared across the form suites) ----------------


def expected_flow_identity(schema_hash: str, endpoint_uri: str | None = None) -> str:
    """The published Flow's identity, computed independently of the plugin: sha256 hex over the
    compact sorted JSON of the schema hash and the endpoint URI. It is the Flow name's suffix on
    Meta and the flow-id cache key, so it is pinned here as the wire-visible value it is."""
    canonical = json.dumps(
        {"schema_hash": schema_hash, "endpoint_uri": endpoint_uri}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def expected_flow_name(schema_hash: str, endpoint_uri: str | None = None) -> str:
    """The name the plugin gives (and looks up) a published Flow on the WABA."""
    return f"tai42-form-{expected_flow_identity(schema_hash, endpoint_uri)}"


def listed_flow(flow_id: str, name: str, status: str) -> dict[str, Any]:
    """One item of Meta's ``GET /{waba_id}/flows`` list, in the documented default shape."""
    return {"id": flow_id, "name": name, "status": status, "categories": ["OTHER"], "validation_errors": []}


def flow_list_page(*flows: dict[str, Any], after: str | None = None, more: bool = False) -> httpx.Response:
    """One page of Meta's ``GET /{waba_id}/flows`` answer.

    ``after`` is the page's ``paging.cursors.after``; ``more`` adds the ``paging.next`` URL Meta
    sends when another page follows (absent on the last page).
    """
    cursors: dict[str, str] = {"before": "cursor-before"}
    if after is not None:
        cursors["after"] = after
    paging: dict[str, Any] = {"cursors": cursors}
    if more:
        paging["next"] = "https://graph.facebook.com/v23.0/next-page-of-flows"
    return response(200, json={"data": list(flows), "paging": paging})


# --- The phone side of a rendered Flow screen -------------------------------------

_REFERENCE = re.compile(r"\$\{(form|data)\.(\w+)\}")


def _read(match: re.Match[str], entered: Mapping[str, Any], data: Mapping[str, Any]) -> Any:
    return (entered if match.group(1) == "form" else data).get(match.group(2), "")


def _drawn_names(node: object, entered: Mapping[str, Any], data: Mapping[str, Any], out: set[str]) -> None:
    # The control names the phone draws: an ``If`` branch only when its one ``<reference> == '<v>'``
    # (or ``!= ''``) comparison holds for the entered values and the screen's data.
    if isinstance(node, list):
        for item in node:
            _drawn_names(item, entered, data, out)
    elif isinstance(node, dict):
        if node.get("type") == "If":
            match = re.fullmatch(r"(\$\{(?:form|data)\.\w+\}) (==|!=) '(.*)'", node["condition"])
            assert match is not None, f"unmodelled If condition {node['condition']!r}"
            value = _read(_REFERENCE.fullmatch(match.group(1)), entered, data)  # type: ignore[arg-type]
            if (value == match.group(3)) == (match.group(2) == "=="):
                _drawn_names(node["then"], entered, data, out)
            return
        if isinstance(node.get("name"), str):
            out.add(node["name"])


def phone_payload(
    screen: dict[str, Any],
    payload: Mapping[str, Any],
    entered: Mapping[str, Any],
    data: Mapping[str, Any] | None = None,
    *,
    undrawn: Any = "",
) -> dict[str, Any]:
    """An action ``payload`` of ``screen`` as the phone sends it, from the values the person entered.

    ``entered`` is keyed by control name. A plain ``${form.<name>}`` reads the entered value of a drawn
    control (empty when the person left it empty) and ``undrawn`` for a control under an ``If`` that
    does not hold; a ``${data.<key>}`` reads the screen's ``data``. Any other expression over several
    references reaches the endpoint empty.
    """
    data = data or {}
    drawn: set[str] = set()
    _drawn_names(screen["layout"]["children"], entered, data, drawn)
    out: dict[str, Any] = {}
    for key, value in payload.items():
        match = _REFERENCE.fullmatch(value) if isinstance(value, str) else None
        if match is not None and match.group(1) == "form":
            out[key] = entered.get(match.group(2), "") if match.group(2) in drawn else undrawn
        elif match is not None:
            out[key] = _read(match, entered, data)
        elif isinstance(value, str) and "${" in value:
            out[key] = ""
        else:
            out[key] = value
    return out


def phone_footer_payload(
    screen: dict[str, Any],
    entered: Mapping[str, Any],
    data: Mapping[str, Any] | None = None,
    *,
    undrawn: Any = "",
) -> dict[str, Any]:
    """The footer payload of ``screen`` as the phone sends it (:func:`phone_payload`)."""
    payload = screen["layout"]["children"][-1]["on-click-action"]["payload"]
    return phone_payload(screen, payload, entered, data, undrawn=undrawn)
