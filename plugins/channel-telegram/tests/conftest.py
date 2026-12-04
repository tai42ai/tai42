"""Bind a stub app before the plugin is imported.

``register`` registers the channel, inbound route, and startup hook on
``tai42_app`` at import time; a stub bound here (at collection, before any test
imports the plugin) satisfies those. Tests drive HTTP through
``httpx.MockTransport`` and the correlation store through ``FakeRedis``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.channels import InboundAnswerOutcome, InboundAnswerResult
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
    """Dispatches ``client_ctx`` by client class to test-set fakes."""

    def __init__(self) -> None:
        self.by_class: dict[type, Any] = {}

    def client_ctx(self, client_cls: type, settings: Any = None, *, fresh: bool = False, **kwargs: Any) -> _ClientCtx:
        client = self.by_class.get(client_cls)
        if client is None:
            raise RuntimeError(f"test must set a stub client for {client_cls.__name__}")
        return _ClientCtx(client)


class _StubChannels:
    """Records channel registrations and door declarations and stands in for the
    shared inbound-answer ladder (``handle_inbound_answer``) the real skeleton exposes on ``app.channels`` —
    the plugin's test venv cannot import the skeleton, so the ladder is faked at this
    contract seam. A test sets the outcome (or an error) and reads back the call."""

    def __init__(self) -> None:
        self.registered: dict[str, Any] = {}
        self.declared_doors: list[tuple[str, str]] = []
        self.inbound_calls: list[SimpleNamespace] = []
        self.inbound_outcome: InboundAnswerOutcome = InboundAnswerOutcome.NO_CORRELATION
        self.inbound_error: BaseException | None = None

    def register(self, name: str, channel: Any) -> None:
        if name in self.registered:
            raise ValueError(f"channel {name!r} is already registered")
        self.registered[name] = channel

    def declare_door(self, name: str, module: str) -> None:
        self.declared_doors.append((name, module))

    def get(self, name: str) -> Any:
        return self.registered[name]

    def names(self) -> list[str]:
        return sorted(self.registered)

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
        # The resolved absolute mount base register captures at import; a test
        # overrides it to prove setWebhook follows a remapped route base.
        self.mount_base_value = "/api/channels/telegram"
        # The deployment's public address the platform hands out, normalised (no
        # trailing slash); a test sets it to ``None`` for a deployment that declares none.
        self.public_base_url_value: str | None = "https://example.test"

    def mount_base(self) -> str:
        return self.mount_base_value

    def public_base_url(self) -> str | None:
        return self.public_base_url_value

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
    ):
        def decorator(handler):
            self.routes.append(
                SimpleNamespace(
                    path=path, door=door, methods=methods, summary=summary, tags=tags, authed=authed, handler=handler
                )
            )
            return handler

        return decorator


class _StubLifecycle:
    def __init__(self) -> None:
        self.startup_hooks: list[Any] = []

    def on_startup(self, func):
        self.startup_hooks.append(func)
        return func

    def on_shutdown(self, func):
        return func

    def on_reload(self, func):
        return func


class _StubConversations:
    """Records bridge-facet calls; ``accept`` returns a message_id or raises a
    test-set error, ``record_delivery_status`` just records."""

    def __init__(self) -> None:
        self.accept_calls: list[SimpleNamespace] = []
        self.accept_result = "msg-0001"
        self.accept_error: BaseException | None = None
        self.status_calls: list[SimpleNamespace] = []
        self.rejected_calls: list[SimpleNamespace] = []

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
        attachments: Any = None,
        locale: str | None = None,
    ) -> str:
        self.accept_calls.append(
            SimpleNamespace(
                channel=channel,
                our_identity=our_identity,
                client_address=client_address,
                cap_key=cap_key,
                text=text,
                provider_message_id=provider_message_id,
                medium_message_id=medium_message_id,
                reply_to_medium_message_id=reply_to_medium_message_id,
                params=params,
                attachments=attachments,
                locale=locale,
            )
        )
        if self.accept_error is not None:
            raise self.accept_error
        return self.accept_result

    async def record_delivery_status(
        self, channel: str, provider_message_id: str, status: Any, *, errors: Any = None
    ) -> None:
        self.status_calls.append(
            SimpleNamespace(channel=channel, provider_message_id=provider_message_id, status=status, errors=errors)
        )

    async def notify_inbound_rejected(
        self, *, channel_id: str, recipient: str, sender_identity: str, kind: str, reason: Any
    ) -> None:
        self.rejected_calls.append(
            SimpleNamespace(
                channel_id=channel_id,
                recipient=recipient,
                sender_identity=sender_identity,
                kind=kind,
                reason=reason,
            )
        )


class _StubMedia:
    """Stands in for the skeleton's ``app.media`` seam (the plugin's test venv cannot import
    the skeleton). ``ingest_media`` drains the streamed ``source`` (so a torn body surfaces),
    records the call, then returns a test-set :class:`IngestedMedia` or raises a test-set error."""

    def __init__(self) -> None:
        self.ingest_calls: list[SimpleNamespace] = []
        self.ingest_result: Any = None
        self.ingest_error: BaseException | None = None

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
        chunks = [chunk async for chunk in source]
        self.ingest_calls.append(
            SimpleNamespace(
                chunks=chunks,
                kind_hint=kind_hint,
                declared_mime=declared_mime,
                filename=filename,
                declared_size=declared_size,
                origin=origin,
            )
        )
        if self.ingest_error is not None:
            raise self.ingest_error
        return self.ingest_result


class _StubApp:
    def __init__(self) -> None:
        self.channels = _StubChannels()
        self.http = _StubHttp()
        self.lifecycle = _StubLifecycle()
        self.clients = _StubClients()
        self.conversations = _StubConversations()
        self.media = _StubMedia()


_stub_app = _StubApp()
tai42_app.bind(_stub_app)


class FakeRedis:
    """In-memory stand-in for the async Redis commands the correlation store uses.

    ``set`` honours ``nx`` (the store reserves NX for one-pending-per-anchor): a
    reserve on a held key returns ``None`` (redis-py's miss signal), else ``True``; ``eval``
    runs the kit's inbound-delivery scripts."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool | None:
        if nx and key in self.data:
            return None
        self.data[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def exists(self, key: str) -> int:
        return int(key in self.data)

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)
        self.ttls.pop(key, None)

    async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> int:
        """Run the kit's inbound-delivery scripts in Python; refuse any other script."""
        from tai42_kit.conversations.inbound_delivery import _CLAIM_LUA, _COMPLETE_LUA, _RELEASE_LUA

        (key,), args = keys_and_args[:numkeys], keys_and_args[numkeys:]
        held = self.data.get(key)
        if script == _CLAIM_LUA:
            token, lease_seconds, done = args
            if held is None:
                self.data[key], self.ttls[key] = token, int(lease_seconds)
                return 1
            return 0 if held == done else -1
        if script == _COMPLETE_LUA:
            token, window_seconds, done = args
            if held != token:
                return 0
            self.data[key], self.ttls[key] = done, int(window_seconds)
            return 1
        if script == _RELEASE_LUA:
            if held != args[0]:
                return 0
            await self.delete(key)
            return 1
        raise AssertionError(f"FakeRedis.eval was handed an unknown script: {script!r}")


@pytest.fixture
def stub_app() -> _StubApp:
    return _stub_app


@pytest.fixture(autouse=True)
def _reset_conversations() -> Any:
    """Clear recorded bridge-facet and inbound-ladder calls so the singleton stub
    never leaks state across tests."""
    conv = _stub_app.conversations
    conv.accept_calls.clear()
    conv.status_calls.clear()
    conv.rejected_calls.clear()
    conv.accept_result = "msg-0001"
    conv.accept_error = None
    channels = _stub_app.channels
    channels.inbound_calls.clear()
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    channels.inbound_error = None
    media = _stub_app.media
    media.ingest_calls.clear()
    media.ingest_result = None
    media.ingest_error = None
    yield
    conv.accept_calls.clear()
    conv.status_calls.clear()
    conv.rejected_calls.clear()
    conv.accept_error = None
    channels.inbound_calls.clear()
    channels.inbound_error = None
    media.ingest_calls.clear()
    media.ingest_result = None
    media.ingest_error = None


@pytest.fixture
def conversations() -> _StubConversations:
    return _stub_app.conversations


@pytest.fixture
def channels() -> _StubChannels:
    return _stub_app.channels


@pytest.fixture
def media() -> _StubMedia:
    return _stub_app.media


@pytest.fixture
def fake_redis(stub_app: _StubApp):
    redis = FakeRedis()
    stub_app.clients.by_class[RedisClient] = redis
    try:
        yield redis
    finally:
        stub_app.clients.by_class.pop(RedisClient, None)


@pytest.fixture
async def http_recorder(stub_app: _StubApp):
    """An httpx.AsyncClient over MockTransport; records requests, replies via a
    test-set responder (default: Telegram-shaped ok:true sendMessage result)."""
    state = SimpleNamespace(requests=[], responder=None)

    def default_responder(request: httpx.Request) -> httpx.Response:
        # Telegram resolves a send's ``chat_id`` (a numeric id OR an ``@username``) to a
        # numeric ``result.chat.id`` on the reply; the correlation/options writers key by
        # that numeric id. Echo the request's numeric ``chat_id`` as ``result.chat.id``, and
        # a canonical numeric stand-in for a non-numeric (``@username``) send so it too
        # yields a numeric anchor the inbound reader can match.
        try:
            chat_id = json.loads(request.content).get("chat_id")
        except ValueError:
            chat_id = None
        resolved = int(chat_id) if isinstance(chat_id, str) and chat_id.lstrip("-").isdigit() else 777
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42, "chat": {"id": resolved}}})

    def handler(request: httpx.Request) -> httpx.Response:
        state.requests.append(request)
        return (state.responder or default_responder)(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    stub_app.clients.by_class[HttpxClient] = client
    try:
        yield state
    finally:
        stub_app.clients.by_class.pop(HttpxClient, None)
        await client.aclose()


@pytest.fixture(autouse=True)
def channel_env(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """A complete valid CHANNEL_TELEGRAM_* environment; tests override per case.

    Settings caches are reset around every test so env changes are seen. The
    ``integration``-marked live suite is exempt from the injected values: it
    reads the real ambient environment (a fixture credential there would point
    a live test at the real API with fake values) — only the cache reset applies.
    """
    if request.node.get_closest_marker("integration") is not None:
        reset_all_settings()
        yield
        reset_all_settings()
        return
    monkeypatch.setenv("CHANNEL_TELEGRAM_BOT_TOKEN", "123456:test-token")
    monkeypatch.setenv("CHANNEL_TELEGRAM_DEFAULT_RECIPIENT", "777")
    monkeypatch.setenv("CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS", "888,999")
    monkeypatch.setenv("CHANNEL_TELEGRAM_WEBHOOK_SECRET", "s3cret_token")
    monkeypatch.setenv("CHANNEL_TELEGRAM_REDIS_URL", "redis://localhost:6379/0")
    reset_all_settings()
    yield
    reset_all_settings()


def make_inbound_request(
    payload: Any = None,
    headers: dict[str, str] | None = None,
    raw: bytes | None = None,
    chunks: list[bytes] | None = None,
) -> Request:
    """A real Starlette Request aimed at the inbound handler.

    ``chunks`` feeds the body as exactly that sequence of stream messages, so
    a test can prove the handler bounds the body WHILE streaming; the not-yet-
    pulled messages stay inspectable at
    ``request.scope["_pending_body_messages"]``.
    """
    if chunks is None:
        chunks = [raw if raw is not None else json.dumps(payload or {}).encode()]
    messages = [
        {"type": "http.request", "body": chunk, "more_body": i + 1 < len(chunks)} for i, chunk in enumerate(chunks)
    ]
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/channels/telegram/inbound",
        "headers": raw_headers,
        "query_string": b"",
        "_pending_body_messages": messages,
    }

    async def receive():
        return messages.pop(0)

    return Request(scope, receive)


_TOKEN = "123456:test-token"


def _records(*entries: tuple[str, str, str | None, str | None]) -> list[dict]:
    """The stored option side-record shape (a list of ``StoredOption`` dumps) for the given
    ``(callback_data, text, id, description)`` tuples — the JSON the reader parses back."""
    return [
        {"callback_data": cb, "text": text, "id": option_id, "description": description}
        for cb, text, option_id, description in entries
    ]
