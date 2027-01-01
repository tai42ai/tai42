"""Bind a stub app before the plugin is imported.

``register`` registers the channel, inbound route, and startup hook on
``tai42_app`` at import time; a stub bound here (at collection, before any test
imports the plugin) satisfies those. Tests drive HTTP through
``httpx.MockTransport``, the plugin's store through the kit's in-memory Redis and
the bots' connections through ``StubConnectors``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from email.parser import BytesParser
from email.policy import HTTP
from types import SimpleNamespace
from typing import Any, NamedTuple
from urllib.parse import urlencode

import httpx
import pytest
from pydantic import SecretStr
from starlette.requests import Request
from tai42_contract.app import HostedUiPaths, tai42_app
from tai42_contract.connectors.models import (
    ConnectionCredential,
    ConnectionFacts,
    ConnectionRefusal,
    ResolvedConnection,
)
from tai42_contract.connectors.steps import ConnectionSteps
from tai42_contract.interactions import MediaNotFoundError, MediaTooLargeError, StoredMedia
from tai42_kit.clients.impl.http import HttpxClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.clients.testing import ClientsByClass
from tai42_kit.conversations.testing import CorrelationStoreRedis, StubChannels, StubConversations
from tai42_kit.net.request_body import RequestBodyTooLargeError
from tai42_kit.plugins.testing import RecordingLifecycle
from tai42_kit.settings import reset_all_settings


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

    def hosted_ui(self) -> HostedUiPaths:
        return HostedUiPaths(
            login_path="/login",
            claim_fragment_key="claim",
            invite_query_key="invite",
            oauth_callback_path="/oauth-bridge.html",
            connectors_path="/connectors",
            authorize_path="/authorize",
        )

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


_ACCEPT_OPTIONS = ("params", "attachments", "locale")


class _StubMedia:
    """Stands in for the skeleton's ``app.media`` seam (the plugin's test venv cannot import
    the skeleton). ``ingest_media`` drains the streamed ``source`` (so a torn body surfaces),
    records the call, then returns a test-set :class:`IngestedMedia` or raises a test-set error.
    ``read_media`` reads what a test put in ``stored``, under the caller's bound."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.stored: dict[str, StoredMedia] = {}
        self.read_calls: list[tuple[str, int]] = []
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
        own: Any = None,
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
                own=own,
            )
        )
        if self.ingest_error is not None:
            raise self.ingest_error
        return self.ingest_result

    async def read_media(self, media_id: str, *, max_bytes: int) -> StoredMedia:
        self.read_calls.append((media_id, max_bytes))
        stored = self.stored.get(media_id)
        if stored is None:
            raise MediaNotFoundError(f"no media {media_id}")
        if len(stored.data) > max_bytes:
            raise MediaTooLargeError(f"media {media_id} is over {max_bytes} bytes")
        return stored


BOT_ID = "123456"
_TOKEN = "123456:test-token"
CONNECTION_ID = "0b7e4b5e-1111-4a6b-9c55-000000000001"


class StubConnectors:
    """The ``connectors`` facet: the bots a test connects, the reads of them and the errors written on them.

    ``connect`` adds a connection the resolver serves; ``refusals`` holds, by connection id, the text
    the resolver refuses one with. Every read is recorded in ``reads``."""

    def __init__(self) -> None:
        self.steps: dict[str, ConnectionSteps] = {}
        self.reset()

    def reset(self) -> None:
        self.connections: dict[str, ResolvedConnection] = {}
        self.refusals: dict[str, str] = {}
        self.reads: list[tuple[str, ...]] = []
        self.errors: list[tuple[str, str]] = []

    def connect(
        self,
        bot_id: str,
        token: str,
        connection_id: str,
        *,
        way: str = "paste",
        username: str = "acme_bot",
        connector_id: str = "telegram",
        settings: Mapping[str, Any] | None = None,
    ) -> ResolvedConnection:
        now = datetime.now(UTC)
        connection = ResolvedConnection(
            id=connection_id,
            connector_id=connector_id,
            connector_display_name="Telegram",
            way=way,
            kind="external" if way == "signup" else "form",
            owner="alice",
            shared=False,
            account_identity=bot_id,
            details={"username": username},
            settings=dict(settings or {}),
            enabled_sub_services=[],
            single=None,
            created_at=now,
            credential_written_at=now,
            credential=ConnectionCredential(fields={"bot_token": SecretStr(token)}),
        )
        self.connections[connection_id] = connection
        return connection

    def register_connection_steps(self, connector_id: str, steps: ConnectionSteps) -> None:
        self.steps[connector_id] = steps

    def _served(self, connection: ResolvedConnection | None) -> ResolvedConnection | ConnectionRefusal | None:
        if connection is not None and connection.id in self.refusals:
            return ConnectionRefusal(self.refusals[connection.id])
        return connection

    async def resolve_by_account(
        self, connector_id: str, account_identity: str
    ) -> ResolvedConnection | ConnectionRefusal | None:
        self.reads.append(("account", connector_id, account_identity))
        account = (connector_id, account_identity)
        held = (c for c in self.connections.values() if (c.connector_id, c.account_identity) == account)
        return self._served(next(held, None))

    async def resolve_by_id(self, connection_id: str) -> ResolvedConnection | ConnectionRefusal | None:
        self.reads.append(("id", connection_id))
        return self._served(self.connections.get(connection_id))

    async def list_connections(self, connector_id: str) -> list[ConnectionFacts]:
        return [
            ConnectionFacts(
                owner=connection.owner,
                connection_id=connection.id,
                connector_id=connection.connector_id,
                connector_display_name=connection.connector_display_name,
                way=connection.way,
                kind=connection.kind,
                account_identity=connection.account_identity,
                details=connection.details,
                settings=connection.settings,
                state=connection.state,
                state_text=connection.state_text,
                single=connection.single,
                created_at=connection.created_at,
                credential_written_at=connection.credential_written_at,
            )
            for connection in self.connections.values()
            if connection.connector_id == connector_id
        ]

    async def write_error(self, connection_id: str, text: str) -> None:
        self.errors.append((connection_id, text))


class _StubApp:
    def __init__(self) -> None:
        self.channels = StubChannels()
        self.http = _StubHttp()
        self.lifecycle = RecordingLifecycle()
        self.clients = ClientsByClass()
        self.conversations = StubConversations(accept_options=_ACCEPT_OPTIONS)
        self.media = _StubMedia()
        self.connectors = StubConnectors()


_stub_app = _StubApp()
tai42_app.bind(_stub_app)


@pytest.fixture
def stub_app() -> _StubApp:
    return _stub_app


@pytest.fixture(autouse=True)
def _reset_conversations() -> Any:
    """Give each test a fresh bridge-facet stub and clear the inbound-ladder and media calls,
    so no recorded state leaks across tests."""
    _stub_app.conversations = StubConversations(accept_options=_ACCEPT_OPTIONS)
    channels = _stub_app.channels
    channels.reset()
    media = _stub_app.media
    media.reset()
    yield
    _stub_app.conversations = StubConversations(accept_options=_ACCEPT_OPTIONS)
    channels.reset()
    media.reset()


@pytest.fixture(autouse=True)
def connectors() -> StubConnectors:
    """The connections facet, holding one served bot: the default connection of ``channel_env``."""
    stub = _stub_app.connectors
    stub.reset()
    stub.connect(BOT_ID, _TOKEN, CONNECTION_ID)
    return stub


@pytest.fixture
def conversations() -> StubConversations:
    return _stub_app.conversations


@pytest.fixture
def channels() -> StubChannels:
    return _stub_app.channels


@pytest.fixture
def media() -> _StubMedia:
    return _stub_app.media


class FakeMediaFetch:
    """Stands in for the kit's guarded fetch of a file by its url.

    Serves ``served[url]``, its bytes and media type (a small PNG by default), under the caller's
    bound, or raises ``faults[url]``; ``calls`` records each url with the options it was fetched under.
    """

    def __init__(self) -> None:
        self.served: dict[str, tuple[bytes, str | None]] = {}
        self.faults: dict[str, Exception] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, url: str, **options: Any) -> tuple[bytes, str | None]:
        self.calls.append((url, options))
        if url in self.faults:
            raise self.faults[url]
        content, mime_type = self.served.get(url, (b"png-bytes", "image/png"))
        if len(content) > options["max_bytes"]:
            raise RequestBodyTooLargeError(f"media body exceeds the {options['max_bytes']}-byte cap")
        return content, mime_type


@pytest.fixture
def media_fetch(monkeypatch: pytest.MonkeyPatch) -> FakeMediaFetch:
    fake = FakeMediaFetch()
    monkeypatch.setattr("tai42_channel_telegram.outbound_media.fetch_media", fake)
    return fake


class _PluginRedis(CorrelationStoreRedis):
    """The kit's store with ``SET``'s ``XX`` and ``KEEPTTL``, which the sign-up tickets are rewritten with."""

    async def set(
        self,
        key: str,
        value: str,
        nx: bool = False,
        ex: int | None = None,
        *,
        xx: bool = False,
        keepttl: bool = False,
    ) -> bool | None:
        if xx and key not in self.store:
            return None
        if not keepttl:
            self.ttls.pop(key, None)
        return await super().set(key, value, nx=nx, ex=ex)


@pytest.fixture
def fake_redis(stub_app: _StubApp):
    redis = _PluginRedis()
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
        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            chat_id = multipart_parts(request)["chat_id"].content.decode()
        else:
            chat_id = json.loads(request.content).get("chat_id")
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
    monkeypatch.setenv("CHANNEL_TELEGRAM_DEFAULT_CONNECTION", CONNECTION_ID)
    monkeypatch.setenv("CHANNEL_TELEGRAM_DEFAULT_RECIPIENT", "777")
    monkeypatch.setenv("CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS", "888,999")
    monkeypatch.setenv("CHANNEL_TELEGRAM_WEBHOOK_SECRET", "s3cret_token")
    monkeypatch.setenv("CHANNEL_TELEGRAM_REDIS_URL", "redis://localhost:6379/0")
    reset_all_settings()
    yield
    reset_all_settings()


class MultipartPart(NamedTuple):
    """One part of a recorded ``multipart/form-data`` body; ``filename`` is ``None`` for a plain field."""

    filename: str | None
    mime_type: str
    content: bytes


def multipart_parts(request: httpx.Request) -> dict[str, MultipartPart]:
    """The parts of a recorded ``multipart/form-data`` request, by field name."""
    head = b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n"
    parts: dict[str, MultipartPart] = {}
    for part in BytesParser(policy=HTTP).parsebytes(head + request.content).iter_parts():
        name = part.get_param("name", header="content-disposition")
        content = part.get_payload(decode=True)
        assert isinstance(name, str)
        assert isinstance(content, bytes)
        parts[name] = MultipartPart(part.get_filename(), part.get_content_type(), content)
    return parts


def sent_methods(requests: list[httpx.Request]) -> list[str]:
    """The Bot API method of each recorded call, in order."""
    return [request.url.path.rsplit("/", 1)[-1] for request in requests]


def make_request(
    path: str,
    *,
    method: str = "GET",
    path_params: Mapping[str, str] | None = None,
    query: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
    chunks: list[bytes] | None = None,
) -> Request:
    """A real Starlette Request to the plugin's route at ``path``, its path parameters as the router leaves them.

    ``chunks`` feeds the body as exactly that sequence of stream messages, so
    a test can prove a handler bounds the body WHILE streaming; the not-yet-
    pulled messages stay inspectable at
    ``request.scope["_pending_body_messages"]``.
    """
    bodies = chunks if chunks is not None else [b""]
    messages = [
        {"type": "http.request", "body": body, "more_body": i + 1 < len(bodies)} for i, body in enumerate(bodies)
    ]
    scope = {
        "type": "http",
        "method": method,
        "path": f"/api/channels/telegram{path}",
        "path_params": dict(path_params or {}),
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "query_string": urlencode(query or {}).encode(),
        "_pending_body_messages": messages,
    }

    async def receive():
        return messages.pop(0)

    return Request(scope, receive)


def make_inbound_request(
    payload: Any = None,
    headers: dict[str, str] | None = None,
    raw: bytes | None = None,
    chunks: list[bytes] | None = None,
    *,
    bot_id: str = BOT_ID,
) -> Request:
    """A request aimed at the inbound handler of the bot ``bot_id``."""
    if chunks is None:
        chunks = [raw if raw is not None else json.dumps(payload or {}).encode()]
    return make_request(
        f"/inbound/{bot_id}", method="POST", path_params={"bot_id": bot_id}, headers=headers, chunks=chunks
    )


def _records(*entries: tuple[str, str, str | None, str | None]) -> list[dict]:
    """The stored option side-record shape (a list of ``StoredOption`` dumps) for the given
    ``(callback_data, text, id, description)`` tuples — the JSON the reader parses back."""
    return [
        {"callback_data": cb, "text": text, "id": option_id, "description": description}
        for cb, text, option_id, description in entries
    ]
