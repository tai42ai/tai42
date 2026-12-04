"""Bind a light stub app before the plugin is imported.

``register``/``inbound`` register on ``tai42_app`` at import time and the send
paths reach clients via ``tai42_app.clients.client_ctx``; a stub bound here (at
collection, before any test imports the plugin) satisfies all three.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDelivery, InboundAnswerOutcome, InboundAnswerResult
from tai42_kit.clients.impl.http import HttpxClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.settings import reset_all_settings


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
    the skeleton, so the ladder is faked at this contract seam. A test sets the
    outcome (or an error) and reads back the recorded call."""

    def __init__(self) -> None:
        self.registered: dict[str, Any] = {}
        self.declared_doors: list[tuple[str, str]] = []
        self.inbound_calls: list[Any] = []
        self.inbound_outcome: Any = InboundAnswerOutcome.NO_CORRELATION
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
        return InboundAnswerResult(outcome=self.inbound_outcome)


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
                    path=path, door=door, methods=methods, authed=authed, summary=summary, tags=tags, handler=fn
                )
            )
            return fn

        return decorator


class _StubConversations:
    """Records ``accept`` / ``record_delivery_status`` calls and replays a queued
    result or raises a queued exception, so bridge-branch tests assert the exact
    facet args and drive the route/overflow/unknown-sid outcomes."""

    def __init__(self) -> None:
        self.accept_calls: list[dict[str, Any]] = []
        self.status_calls: list[dict[str, Any]] = []
        self.rejected_calls: list[dict[str, Any]] = []
        self.accept_result: str = "msg-stub-id"
        self.accept_error: Exception | None = None
        self.status_error: Exception | None = None
        # Records a receipt-race test seeds, keyed by the outbound ``MessageSid``. Each is a
        # ``SimpleNamespace(delivery_status, pending_receipt)`` and ``record_delivery_status``
        # applies the skeleton receipt seam's contract against it: a receipt on a
        # ``pending_delivery`` record is PARKED (staged on ``pending_receipt``, acked, never
        # raised), one on a ``provisional`` record applies the terminal, one on an
        # already-terminal record is a benign acked no-op — so a door test asserts the parked
        # receipt through the record the door never touches directly.
        self.records: dict[str, SimpleNamespace] = {}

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
        attachments: list[Any] | None = None,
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
                "attachments": attachments,
            }
        )
        if self.accept_error is not None:
            raise self.accept_error
        return self.accept_result

    async def notify_inbound_rejected(
        self, *, channel_id: str, recipient: str, sender_identity: str, kind: str, reason: Any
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
    """Stands in for the skeleton's ``app.media`` served-ingestion facet. A test queues one
    ``IngestedMedia``-shaped result (or an error to raise) per media item and reads back the
    recorded ``ingest_media`` call arguments."""

    def __init__(self) -> None:
        self.ingest_calls: list[dict[str, Any]] = []
        self.ingest_results: list[Any] = []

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
        if not self.ingest_results:
            raise AssertionError("_StubMedia: no queued ingest result")
        item = self.ingest_results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _StubApp:
    def __init__(self) -> None:
        self.channels = _StubChannels()
        self.clients = _StubClients()
        self.http = _StubHttp()
        self.conversations = _StubConversations()
        self.media = _StubMedia()


_stub_app = _StubApp()
tai42_app.bind(_stub_app)


class FakeHttpx:
    """Records every ``post`` call and replays queued responses (or raises queued exceptions)."""

    def __init__(self, events: list[tuple[str, str]] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.responses: list[httpx.Response | Exception] = []
        self.events = events if events is not None else []

    async def post(
        self,
        url: str,
        *,
        data: dict[str, str] | None = None,
        json: Any = None,
        auth: tuple[str, str] | None = None,
    ) -> httpx.Response:
        self.events.append(("http_post", url))
        self.calls.append({"url": url, "data": data, "json": json, "auth": auth})
        if not self.responses:
            raise AssertionError("FakeHttpx: no queued response for post")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeRedis:
    """In-memory stand-in for the async redis commands the correlation store uses."""

    def __init__(self, events: list[tuple[str, str]] | None = None) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        # Absolute expiry in epoch milliseconds, for a key written with ``PXAT``.
        self.pxat: dict[str, int] = {}
        self.events = events if events is not None else []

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

    async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> int | str:
        """Run the Lua scripts the correlation store sends, in Python; refuse any other script."""
        import json

        from tai42_kit.conversations.inbound_delivery import _CLAIM_LUA, _COMPLETE_LUA, _RELEASE_LUA
        from tai42_kit.conversations.reply_window import _ADVANCE_REPLY_WINDOW_LUA

        from tai42_channel_twilio.correlation import _FIRST_RECEIVED_LUA, _RELEASE_PENDING_FOR_LUA

        if script in (_CLAIM_LUA, _COMPLETE_LUA, _RELEASE_LUA):
            return await self._inbound_delivery(script, numkeys, *keys_and_args)
        if script == _ADVANCE_REPLY_WINDOW_LUA:
            return self._advance_reply_window(numkeys, *keys_and_args)
        if script == _FIRST_RECEIVED_LUA:
            return self._first_received(numkeys, *keys_and_args)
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

    def _first_received(self, numkeys: int, *keys_and_args: Any) -> str:
        """The store's first-receipt record: ``SET NX EX`` the receipt time, then return what is stored."""
        self.events.append(("redis_eval", keys_and_args[0]))
        (key,), (received_ms, ttl_seconds) = keys_and_args[:numkeys], keys_and_args[numkeys:]
        if key not in self.store:
            self.store[key] = received_ms
            self.ttls[key] = int(ttl_seconds)
        return self.store[key]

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
    channels.inbound_calls.clear()
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    channels.inbound_error = None
    channels.send_receipt_calls.clear()
    channels.send_receipt_result = False
    yield _stub_app
    _stub_app.clients.by_class.clear()
    _stub_app.clients.ctx_kwargs.clear()
    _stub_app.conversations = _StubConversations()
    _stub_app.media = _StubMedia()
    channels.inbound_calls.clear()
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    channels.inbound_error = None
    channels.send_receipt_calls.clear()
    channels.send_receipt_result = False


_ENV_VARS = (
    "CHANNEL_TWILIO_ACCOUNT_SID",
    "CHANNEL_TWILIO_AUTH_TOKEN",
    "CHANNEL_TWILIO_FROM",
    "CHANNEL_TWILIO_ALLOWED_RECIPIENTS",
    "CHANNEL_TWILIO_DEFAULT_RECIPIENT",
    "CHANNEL_TWILIO_API_BASE_URL",
    "CHANNEL_TWILIO_REDIS_URL",
    "CHANNEL_TWILIO_HTTP_TIMEOUT_SECONDS",
    "CHANNEL_TWILIO_DEDUPE_TTL",
)


@pytest.fixture
def twilio_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("CHANNEL_TWILIO_ACCOUNT_SID", "ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx")
    monkeypatch.setenv("CHANNEL_TWILIO_AUTH_TOKEN", "testtoken")
    monkeypatch.setenv("CHANNEL_TWILIO_FROM", "+15550000001")
    # The default recipient is deliberately NOT on the allowlist: the allowlist
    # gates only caller-requested recipients, never the operator's default.
    monkeypatch.setenv("CHANNEL_TWILIO_DEFAULT_RECIPIENT", "+15550000002")
    monkeypatch.setenv("CHANNEL_TWILIO_ALLOWED_RECIPIENTS", "+15550000003,whatsapp:+15550000004")
    monkeypatch.setenv("CHANNEL_TWILIO_REDIS_URL", "redis://test/0")
    # The cached settings singletons must never leak a previous test's env.
    reset_all_settings()
    yield
    reset_all_settings()


@pytest.fixture
def no_twilio_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No ``CHANNEL_TWILIO_*`` env at all, settings caches reset before and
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
    return fake


@pytest.fixture
def fake_redis(stub_app: _StubApp, fake_httpx: FakeHttpx) -> FakeRedis:
    # Share one event log with the HTTP fake so ordering across the two
    # backends (reserve-before-send) is assertable.
    fake = FakeRedis(events=fake_httpx.events)
    stub_app.clients.by_class[RedisClient] = fake
    return fake


@pytest.fixture
def channels(stub_app: _StubApp) -> _StubChannels:
    return stub_app.channels


def make_delivery(**overrides: Any) -> ChannelDelivery:
    """A valid ``ChannelDelivery`` with a tz-aware deadline a few minutes ahead."""
    fields: dict[str, Any] = {
        "interaction_id": "int-1",
        "question": "Deploy to prod?",
        "answer_format": "text",
        "options": None,
        "callback_url": "https://app.example/api/interactions/callback/ticket-1",
        "timeout_at": datetime.now(UTC) + timedelta(minutes=5),
        "sensitive": False,
    }
    fields.update(overrides)
    return ChannelDelivery(**fields)


def compute_signature(token: str, url: str, pairs: list[tuple[str, str]]) -> str:
    """Twilio's documented signature: base64(HMAC-SHA1(token, url + sorted name+value pairs))."""
    payload = url + "".join(name + value for name, value in sorted(pairs))
    return base64.b64encode(hmac.new(token.encode("utf-8"), payload.encode("utf-8"), hashlib.sha1).digest()).decode(
        "ascii"
    )


def build_request(
    path: str = "/api/channels/twilio/inbound",
    *,
    body: bytes,
    headers: dict[str, str],
    query: bytes = b"",
    scheme: str = "http",
    chunks: list[bytes] | None = None,
) -> Request:
    """A Starlette ``Request`` over a minimal ASGI scope with a streamed body.

    ``chunks`` overrides the single-message body stream (for the bounded-read
    test, which needs the body delivered in pieces).
    """
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query,
        "scheme": scheme,
        "server": ("app-internal", 8000),
        "client": ("203.0.113.7", 4711),
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()],
    }
    messages = [{"type": "http.request", "body": part, "more_body": True} for part in (chunks or [body])]
    messages[-1]["more_body"] = False
    queue = list(messages)

    async def receive() -> dict[str, Any]:
        return queue.pop(0)

    return Request(scope, receive)


def signed_request(
    pairs: list[tuple[str, str]],
    token: str = "testtoken",
    *,
    path: str = "/api/channels/twilio/inbound",
    proto: str = "https",
    host: str = "public.example",
    query: str = "",
    sign_url: str | None = None,
    signature: str | None = None,
    omit_signature: bool = False,
    tamper: Callable[[dict[str, str]], None] | None = None,
) -> Request:
    """A validly-signed inbound request as Twilio would send it through a proxy.

    The signature is computed over the PUBLIC url (``proto://host + path [+ ?query]``,
    overridable via ``sign_url``) while the ASGI scope carries the internal
    scheme/host — exactly the deployment shape the handler must reconstruct.
    ``tamper`` mutates the final header dict; ``signature`` substitutes a
    precomputed value; ``omit_signature`` drops the header entirely.
    """
    body = urlencode(pairs).encode("utf-8")
    url = sign_url if sign_url is not None else f"{proto}://{host}{path}" + (f"?{query}" if query else "")
    headers = {
        "host": "app-internal:8000",
        "content-type": "application/x-www-form-urlencoded",
        "x-forwarded-proto": proto,
        "x-forwarded-host": host,
    }
    if not omit_signature:
        headers["x-twilio-signature"] = signature if signature is not None else compute_signature(token, url, pairs)
    if tamper is not None:
        tamper(headers)
    return build_request(path, body=body, headers=headers, query=query.encode("ascii"))


def response(status_code: int, *, json: Any = None, text: str | None = None) -> httpx.Response:
    """A real ``httpx.Response`` (with a request attached) for the fake client queues."""
    kwargs: dict[str, Any] = {"request": httpx.Request("POST", "https://queued.example/")}
    if json is not None:
        kwargs["json"] = json
    if text is not None:
        kwargs["text"] = text
    return httpx.Response(status_code, **kwargs)
