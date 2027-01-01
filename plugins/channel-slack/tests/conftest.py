"""Bind a light stub app before the plugin is imported, and provide the shared
fakes/helpers.

``inbound`` registers its route and ``register`` the channel and its connector's steps on
``tai42_app`` at import time, and outbound calls reach clients via
``tai42_app.clients.client_ctx``; a stub bound here (at collection, before any
test imports the plugin) satisfies all three. Tests wire clients per class: an
``httpx.AsyncClient`` over a scripted ``MockTransport`` under ``HttpxClient`` and
a :class:`FakeRedis` under ``RedisClient``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from collections.abc import AsyncIterator, Callable, Collection, Iterator, Mapping, MutableMapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

import fakeredis
import httpx
import pytest
from pydantic import SecretStr
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDelivery, Correlation
from tai42_contract.connectors.models import (
    ConnectionCredential,
    ConnectionFacts,
    ConnectionRefusal,
    ResolvedConnection,
)
from tai42_contract.connectors.steps import ConnectionSteps
from tai42_contract.interactions import AnswerFormat, FormReactionEvent, FormShapeError, QuestionFormat
from tai42_contract.interactions.models import (
    MEDIA_ROUTE_PREFIX,
    IngestedMedia,
    MediaItem,
    MediaKind,
    MediaOrigin,
)
from tai42_kit.clients.impl.http import HttpxClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.clients.testing import ClientsByClass
from tai42_kit.conversations.pending_reply import encode_correlation_record
from tai42_kit.conversations.testing import StubChannels, StubConversations
from tai42_kit.plugins.testing import RecordingLifecycle
from tai42_kit.settings import reset_all_settings
from tai42_kit.settings.testing import settings_env_cleared

from tai42_channel_slack.connection import SlackBot

TEST_SIGNING_SECRET = "test-signing-secret"
TEST_BOT_TOKEN = "xoxb-test-token"
TEST_DEFAULT_RECIPIENT = "C0TESTCHAN"
TEST_ALLOWED_RECIPIENT = "C0ALLOWED1"
TEST_BOT_USER_ID = "U0BOTSELF"
TEST_WORKSPACE_ID = "T0WORKSPACE"
TEST_CONNECTION_ID = "00000000-0000-4000-8000-000000000001"

_ENV_VARS = (
    "CHANNEL_SLACK_SIGNING_SECRET",
    "CHANNEL_SLACK_DEFAULT_CONNECTION",
    "CHANNEL_SLACK_ALLOWED_RECIPIENTS",
    "CHANNEL_SLACK_DEFAULT_RECIPIENT",
    "CHANNEL_SLACK_API_BASE_URL",
    "CHANNEL_SLACK_REDIS_URL",
    "CHANNEL_SLACK_HTTP_TIMEOUT_SECONDS",
)


class _StubInteractions:
    """Stands in for the skeleton's ``app.interactions`` reaction chokepoint and shape check.

    The plugin's test venv cannot import the skeleton that hosts the real ``react`` and
    ``form_shape_errors`` facets, so they are faked at this contract seam. A test sets
    ``react_result`` (a form update) or ``react_error`` (raised, standing in for a
    closed/malformed/handler failure) and reads back the recorded ``react`` calls; it sets
    ``shape_judge`` (the values checked -> their shape errors; none when unset) and reads back the
    recorded ``form_shape_errors`` calls. ``question_format`` builds the FORM question from the ask's
    arguments, as the ask door's mapping does."""

    def __init__(self) -> None:
        self.react_calls: list[SimpleNamespace] = []
        self.react_result: dict[str, Any] = {}
        self.react_error: BaseException | None = None
        self.shape_calls: list[SimpleNamespace] = []
        self.shape_judge: Callable[[Mapping[str, Any]], list[FormShapeError]] | None = None

    def reset(self) -> None:
        self.react_calls.clear()
        self.react_result = {}
        self.react_error = None
        self.shape_calls.clear()
        self.shape_judge = None

    def question_format(
        self,
        answer_format: str,
        *,
        options: list[str] | None = None,
        schema: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        pages: list[dict[str, Any]] | None = None,
        reactions: dict[str, Any] | None = None,
        time_zone: str | None = None,
    ) -> QuestionFormat:
        payload: dict[str, Any] = {"schema": schema}
        for key, value in (("data", data), ("pages", pages), ("reactions", reactions)):
            if value is not None:
                payload[key] = value
        return QuestionFormat(answer_format=AnswerFormat(answer_format), format_payload=payload, time_zone=time_zone)

    def form_shape_errors(
        self,
        question: QuestionFormat,
        values: Mapping[str, Any],
        *,
        fields: Collection[str] | None = None,
        partial: bool = False,
    ) -> list[FormShapeError]:
        self.shape_calls.append(SimpleNamespace(question=question, values=dict(values), fields=fields, partial=partial))
        return self.shape_judge(values) if self.shape_judge is not None else []

    async def react(
        self, interaction_id: str, event: FormReactionEvent, partial_values: dict[str, Any]
    ) -> dict[str, Any]:
        self.react_calls.append(
            SimpleNamespace(interaction_id=interaction_id, event=event, partial_values=partial_values)
        )
        if self.react_error is not None:
            raise self.react_error
        return self.react_result


class _StubHttp:
    """Records every route registered through ``tai42_app.http.custom_route``."""

    def __init__(self) -> None:
        self.routes: dict[str, SimpleNamespace] = {}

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
    ) -> Any:
        def decorator(handler: Any) -> Any:
            self.routes[path] = SimpleNamespace(
                handler=handler,
                methods=methods,
                door=door,
                authed=authed,
                summary=summary,
                tags=tags,
            )
            return handler

        return decorator


_ACCEPT_OPTIONS = ("params", "attachments")

# The platform's own text of each reply the channel draws, by code.
_BUILT_IN_REPLIES = {
    "question_unavailable": "This question is no longer available.",
    "form_update_failed": "Sorry, this form could not be updated right now. Please try again.",
    "answer_rejected": "Sorry, that didn't match what the question expects. {reason} Please try again.",
    "no_reason_retry": "The answer wasn't in the expected format.",
    "field_required": "This field is required",
    "field_minimum": "Enter a number of at least {min}",
}


class _Replies:
    """One conversation's replies: the route's own ``texts`` over the platform's."""

    def __init__(self, texts: Mapping[str, str]) -> None:
        self._texts = {**_BUILT_IN_REPLIES, **texts}

    def text(self, code: str, **tokens: str | float) -> str:
        text = self._texts[code]
        for token, value in tokens.items():
            text = text.replace(f"{{{token}}}", str(value))
        return text


class _StubConversations(StubConversations):
    """The bridge stub, and the replies of its conversations.

    ``routes`` holds the texts each workspace's route sets, by code and language; ``languages`` the language
    of each conversation, English where it names none.
    """

    def __init__(self) -> None:
        super().__init__(accept_options=_ACCEPT_OPTIONS)
        self.routes: dict[str, dict[str, dict[str, str]]] = {}
        self.languages: dict[str, str] = {}

    async def reply_texts(
        self, *, channel: str, our_identity: str | None, client_address: str | None, inbound_locale: str | None
    ) -> _Replies:
        assert channel == "slack"
        language = self.languages.get(client_address or "", "en")
        route = self.routes.get(our_identity or "", {})
        return _Replies({code: texts[language] for code, texts in route.items() if language in texts})


class _StubMedia:
    """Stands in for the served-media ingestion facet (``app.media``).

    The plugin's test venv cannot import the skeleton that hosts the real chokepoint, so it
    is faked at this contract seam. Each ``ingest_media`` call drains the streamed ``source``
    (mirroring the real per-chunk read), records the arguments, then returns the next queued
    :class:`IngestedMedia` — or raises the next queued error — so a test drives success and
    every failure class. ``ingest_default`` answers when the queue is empty; a dry queue with
    no default is a loud test error, never a silent stand-in.
    """

    def __init__(self) -> None:
        self.ingest_calls: list[SimpleNamespace] = []
        self.ingest_results: list[IngestedMedia | BaseException] = []
        self.ingest_default: IngestedMedia | None = None

    def reset(self) -> None:
        self.ingest_calls.clear()
        self.ingest_results.clear()
        self.ingest_default = None

    async def ingest_media(
        self,
        *,
        source: AsyncIterator[bytes],
        kind_hint: Any,
        declared_mime: str | None,
        filename: str | None,
        declared_size: int | None,
        origin: MediaOrigin,
        own: Any = None,
    ) -> IngestedMedia:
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
        if self.ingest_results:
            result = self.ingest_results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        if self.ingest_default is not None:
            return self.ingest_default
        raise AssertionError("no ingest result configured for this call")


def make_connection(
    connection_id: str = TEST_CONNECTION_ID,
    workspace_id: str = TEST_WORKSPACE_ID,
    bot_user_id: str = TEST_BOT_USER_ID,
    token: str = TEST_BOT_TOKEN,
    settings: dict[str, Any] | None = None,
) -> ResolvedConnection:
    """A workspace's served connection."""
    made_at = datetime(2026, 1, 1, tzinfo=UTC)
    return ResolvedConnection(
        id=connection_id,
        connector_id="slack_bot",
        connector_display_name="Slack bot",
        way="paste",
        kind="form",
        owner="alice",
        shared=False,
        account_identity=workspace_id,
        details={"bot_user_id": bot_user_id, "team_name": "Acme"},
        settings=settings or {},
        enabled_sub_services=[],
        single=None,
        created_at=made_at,
        credential_written_at=made_at,
        credential=ConnectionCredential(fields={"bot_token": SecretStr(token)}),
    )


def make_bot() -> SlackBot:
    """The bot of :func:`make_connection`'s default connection."""
    return SlackBot(
        connection_id=TEST_CONNECTION_ID,
        workspace_id=TEST_WORKSPACE_ID,
        bot_user_id=TEST_BOT_USER_ID,
        token=SecretStr(TEST_BOT_TOKEN),
    )


class _StubConnectors:
    """Stands in for ``app.connectors``: the registered steps, the connections' reads and the error writer.

    ``connections`` holds what each connection id answers, one served workspace after a reset; a refusal
    stands under the workspace ``refused_workspaces`` gives its id. ``errors`` records each write, which
    raises ``write_failure`` when a test sets it."""

    def __init__(self) -> None:
        self.steps: dict[str, ConnectionSteps] = {}
        self.connections: dict[str, ResolvedConnection | ConnectionRefusal] = {}
        self.refused_workspaces: dict[str, str] = {}
        self.errors: list[tuple[str, str]] = []
        self.write_failure: Exception | None = None
        self.reset()

    def reset(self) -> None:
        self.connections = {TEST_CONNECTION_ID: make_connection()}
        self.refused_workspaces = {}
        self.errors.clear()
        self.write_failure = None

    def refuse(self, text: str) -> None:
        """Answer the default workspace's reads with the resolver's refusal ``text``."""
        self.connections[TEST_CONNECTION_ID] = ConnectionRefusal(text)
        self.refused_workspaces[TEST_CONNECTION_ID] = TEST_WORKSPACE_ID

    def register_connection_steps(self, connector_id: str, steps: ConnectionSteps) -> None:
        if connector_id in self.steps:
            raise ValueError(f"the connection steps of connector {connector_id!r} are already registered")
        self.steps[connector_id] = steps

    async def resolve_by_account(
        self, connector_id: str, account_identity: str
    ) -> ResolvedConnection | ConnectionRefusal | None:
        assert connector_id == "slack_bot"
        for connection_id, connection in self.connections.items():
            workspace_id = (
                self.refused_workspaces.get(connection_id)
                if isinstance(connection, ConnectionRefusal)
                else connection.account_identity
            )
            if workspace_id == account_identity:
                return connection
        return None

    async def resolve_by_id(self, connection_id: str) -> ResolvedConnection | ConnectionRefusal | None:
        return self.connections.get(connection_id)

    async def list_connections(self, connector_id: str) -> list[ConnectionFacts]:
        assert connector_id == "slack_bot"
        names = ConnectionFacts.model_fields
        return [
            ConnectionFacts(
                connection_id=connection.id,
                **{name: value for name, value in connection if name in names},
            )
            for connection in self.connections.values()
            if isinstance(connection, ResolvedConnection)
        ]

    async def write_error(self, connection_id: str, text: str) -> None:
        self.errors.append((connection_id, text))
        if self.write_failure is not None:
            raise self.write_failure


class _StubApp:
    def __init__(self) -> None:
        self.connectors = _StubConnectors()
        self.channels = StubChannels()
        self.http = _StubHttp()
        self.clients = ClientsByClass()
        self.conversations = _StubConversations()
        self.media = _StubMedia()
        self.lifecycle = RecordingLifecycle()
        self.interactions = _StubInteractions()


_stub_app = _StubApp()
# Bind at import time so the first import of any plugin module (its
# module-level registration side-effects) has an app to register against.
tai42_app.bind(_stub_app)


class _Values(MutableMapping[str, Any]):
    """Each key's value: a string's text, a hash's fields, a set's members, a list's items."""

    def __init__(self, redis: Any) -> None:
        self._redis = redis

    def __getitem__(self, key: str) -> Any:
        reads: dict[str, Callable[[], Any]] = {
            "string": lambda: self._redis.get(key),
            "hash": lambda: self._redis.hgetall(key),
            "set": lambda: self._redis.smembers(key),
            "list": lambda: self._redis.lrange(key, 0, -1),
        }
        kind = self._redis.type(key)
        if kind == "none":
            raise KeyError(key)
        return reads[kind]()

    def __setitem__(self, key: str, value: str) -> None:
        self._redis.set(key, value)

    def __delitem__(self, key: str) -> None:
        if not self._redis.delete(key):
            raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(sorted(self._redis.keys()))

    def __len__(self) -> int:
        return self._redis.dbsize()


class _Lifetimes(MutableMapping[str, int]):
    """The seconds each key that lapses still has."""

    def __init__(self, redis: Any) -> None:
        self._redis = redis

    def __getitem__(self, key: str) -> int:
        seconds = self._redis.ttl(key)
        if seconds < 0:
            raise KeyError(key)
        return seconds

    def __setitem__(self, key: str, seconds: int) -> None:
        self._redis.expire(key, seconds)

    def __delitem__(self, key: str) -> None:
        self._redis.persist(key)

    def __iter__(self) -> Iterator[str]:
        return iter([key for key in sorted(self._redis.keys()) if self._redis.ttl(key) >= 0])

    def __len__(self) -> int:
        return sum(1 for _ in self)


class FakeRedis(fakeredis.FakeAsyncRedis):
    """An in-process Redis that runs the stores' scripts, its keys read and seeded by ``store`` and ``ttls``."""

    def __init__(self) -> None:
        server = fakeredis.FakeServer()
        super().__init__(server=server, decode_responses=True)
        keys = fakeredis.FakeRedis(server=server, decode_responses=True)
        self.store = _Values(keys)
        self.ttls = _Lifetimes(keys)


class ScriptedHttp:
    """A ``MockTransport`` script: records every request, pops queued results.

    Queue an ``httpx.Response`` to answer a request or an exception instance to
    raise it as a transport failure. Running dry is a loud test error, never a
    silent default response.
    """

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.results: list[httpx.Response | Exception] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.results:
            raise AssertionError(f"no scripted response left for {request.url}")
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def stub_app() -> _StubApp:
    return _stub_app


@pytest.fixture
def stub_conversations() -> Iterator[_StubConversations]:
    """A fresh bridge facet stub for the test, replaced again after it, so accept-call
    assertions never leak across tests."""
    _stub_app.conversations = _StubConversations()
    try:
        yield _stub_app.conversations
    finally:
        _stub_app.conversations = _StubConversations()


@pytest.fixture
def stub_media() -> Iterator[_StubMedia]:
    """The served-media ingestion stub on ``app.media``, state reset around each test so
    ingest-call and result-queue assertions never leak."""
    media = _stub_app.media
    media.reset()
    try:
        yield media
    finally:
        media.reset()


@pytest.fixture
def channels() -> Iterator[StubChannels]:
    """The inbound-answer-ladder stub on ``app.channels``, state reset around each
    test so outcome/call assertions never leak."""
    stub = _stub_app.channels
    stub.reset()
    try:
        yield stub
    finally:
        stub.reset()


@pytest.fixture
def connectors() -> Iterator[_StubConnectors]:
    """The connections stub on ``app.connectors``, one workspace served, its state reset around each test."""
    stub = _stub_app.connectors
    stub.reset()
    try:
        yield stub
    finally:
        stub.reset()


@pytest.fixture
def interactions() -> Iterator[_StubInteractions]:
    """The reaction-chokepoint stub on ``app.interactions``, state reset around each
    test so react-call/result assertions never leak."""
    stub = _stub_app.interactions
    stub.reset()
    try:
        yield stub
    finally:
        stub.reset()


@pytest.fixture
def fake_redis() -> Iterator[FakeRedis]:
    """A :class:`FakeRedis` wired into ``client_ctx`` under ``RedisClient``."""
    redis = FakeRedis()
    _stub_app.clients.by_class[RedisClient] = redis
    try:
        yield redis
    finally:
        _stub_app.clients.by_class.pop(RedisClient, None)


def seed_correlation(fake_redis: FakeRedis, corr_key: str, callback_url: str) -> None:
    """Store a pending correlation record (interaction ``int-7``, retry on mismatch) under ``corr_key`` for 300s."""
    entry = Correlation(
        callback_url=callback_url, interaction_id="int-7", ttl_deadline=datetime(2999, 1, 1, tzinfo=UTC)
    )
    fake_redis.store[corr_key] = encode_correlation_record(entry)
    fake_redis.ttls[corr_key] = 300


@pytest.fixture
async def http_script() -> AsyncIterator[ScriptedHttp]:
    """A scripted ``httpx.AsyncClient`` wired into ``client_ctx`` under
    ``HttpxClient``; outbound payloads are asserted from ``.requests``."""
    script = ScriptedHttp()
    client = httpx.AsyncClient(transport=httpx.MockTransport(script.handler))
    _stub_app.clients.by_class[HttpxClient] = client
    try:
        yield script
    finally:
        _stub_app.clients.by_class.pop(HttpxClient, None)
        await client.aclose()


@pytest.fixture
def slack_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The ``CHANNEL_SLACK_*`` env vars set (the signing secret, the default connection, one
    allowlisted recipient, a default recipient, the store URL), settings caches reset
    before and after — cached settings never leak across tests."""
    monkeypatch.setenv("CHANNEL_SLACK_SIGNING_SECRET", TEST_SIGNING_SECRET)
    monkeypatch.setenv("CHANNEL_SLACK_DEFAULT_CONNECTION", TEST_CONNECTION_ID)
    monkeypatch.setenv("CHANNEL_SLACK_ALLOWED_RECIPIENTS", TEST_ALLOWED_RECIPIENT)
    monkeypatch.setenv("CHANNEL_SLACK_DEFAULT_RECIPIENT", TEST_DEFAULT_RECIPIENT)
    monkeypatch.setenv("CHANNEL_SLACK_REDIS_URL", "redis://correlation-store:6379/0")
    reset_all_settings()
    try:
        yield
    finally:
        reset_all_settings()


@pytest.fixture
def no_slack_env() -> Iterator[None]:
    """No ``CHANNEL_SLACK_*`` env at all, settings caches reset before and
    after — the unconfigured/fail-closed branches."""
    with settings_env_cleared(_ENV_VARS):
        yield


def make_delivery(
    answer_format: str = "text",
    options: list[str] | None = None,
    timeout_at: datetime | None = None,
    callback_url: str = "http://gateway/api/interactions/callback/ticket-1",
    recipient: str | None = None,
    schema: dict[str, Any] | None = None,
    interaction_id: str = "int-1",
    media: list[MediaItem] | None = None,
    data: Any = None,
    pages: Any = None,
    wording: Any = None,
    on_mismatch: Any = None,
    time_zone: str | None = None,
) -> ChannelDelivery:
    """A valid ``ChannelDelivery`` with a comfortably-future default budget.

    ``wording`` is the per-send catalogue (a :class:`Wording` or a mapping coerced into one);
    ``on_mismatch`` the ask's digression policy (``AnswerMismatchPolicy``), defaulted by the model.
    """
    extras: dict[str, Any] = {}
    if on_mismatch is not None:
        extras["on_mismatch"] = on_mismatch
    return ChannelDelivery(
        interaction_id=interaction_id,
        recipient=recipient,
        question="Deploy to production?",
        answer_format=answer_format,
        options=options,
        schema=schema,
        data=data,
        pages=pages,
        wording=wording,
        media=media,
        callback_url=callback_url,
        timeout_at=timeout_at or (datetime.now(UTC) + timedelta(minutes=10)),
        sensitive=False,
        time_zone=time_zone,
        **extras,
    )


def make_interactive_body(payload: dict[str, Any]) -> bytes:
    """A Slack interactivity POST body: ``application/x-www-form-urlencoded`` with
    the JSON envelope in the ``payload`` field (what the signature covers)."""
    return urlencode({"payload": json.dumps(payload)}).encode()


def make_request(body: bytes, headers: dict[str, str]) -> Request:
    """A starlette ``Request`` over a raw ASGI scope carrying ``body`` — drives
    the captured route handler directly."""
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/channels/slack/inbound",
        "query_string": b"",
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()],
    }
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


def body_json(response: Any) -> Any:
    """The response body decoded as JSON (``Response.body`` may be a memoryview)."""
    return json.loads(bytes(response.body))


def signed_headers(body: bytes, secret: str, timestamp: int | None = None) -> dict[str, str]:
    """A valid ``X-Slack-Request-Timestamp`` + ``X-Slack-Signature`` pair for
    ``body`` (defaults to now), so flow tests go through REAL verification."""
    ts = int(time.time()) if timestamp is None else timestamp
    base = b"v0:" + str(ts).encode("ascii") + b":" + body
    digest = hmac.new(secret.encode("utf-8"), base, hashlib.sha256).hexdigest()
    return {
        "X-Slack-Request-Timestamp": str(ts),
        "X-Slack-Signature": f"v0={digest}",
    }


def _ok_response(ts: str | None = "1712345678.000100", channel: str | None = TEST_DEFAULT_RECIPIENT) -> httpx.Response:
    """A ``chat.postMessage`` success body: the posted ``ts`` and the conversation id it landed in."""
    body: dict[str, object] = {"ok": True}
    if ts is not None:
        body["ts"] = ts
    if channel is not None:
        body["channel"] = channel
    return httpx.Response(200, json=body)


def make_ingested(
    *,
    media_id: str | None = None,
    kind: MediaKind = MediaKind.IMAGE,
    mime: str = "image/png",
    size: int = 2048,
    sha256: str = "a" * 64,
    filename: str | None = None,
    pending: bool = False,
) -> IngestedMedia:
    """An :class:`IngestedMedia` a stubbed ``ingest_media`` returns.

    ``media_id`` is the SERVED id (a valid 43-char token minted fresh when unset, so each
    call is distinct); ``item`` carries the served route url and, for a document, the
    SANITISED filename — set ``filename`` distinct from a test's raw vendor name to prove the
    bridge sources the sanitised value, never the raw one. Assert against the returned
    ``media_id`` / ``item.url``, not a literal.
    """
    resolved_id = media_id if media_id is not None else secrets.token_urlsafe(32)
    item = MediaItem(
        kind=kind,
        url=f"{MEDIA_ROUTE_PREFIX}{resolved_id}",
        caption=None,
        filename=filename if kind is MediaKind.DOCUMENT else None,
    )
    return IngestedMedia(item=item, media_id=resolved_id, size=size, sha256=sha256, mime=mime, pending=pending)


class FakeStream:
    """A :class:`~tai42_kit.net.MediaStream`-shaped object a fake ``open_media_stream`` yields."""

    def __init__(
        self,
        *,
        content_type: str | None = "image/png",
        content_length: int | None = None,
        host: str = "files.slack.com",
        chunks: tuple[bytes, ...] = (b"\x89PNG\r\n\x1a\n", b"payload"),
    ) -> None:
        self.content_type = content_type
        self.content_length = content_length
        self.host = host
        self._chunks = chunks

    @property
    def chunks(self) -> AsyncIterator[bytes]:
        async def _gen() -> AsyncIterator[bytes]:
            for chunk in self._chunks:
                yield chunk

        return _gen()


def fake_open_media_stream(
    stream: FakeStream | None = None,
    *,
    error: BaseException | None = None,
    calls: list[SimpleNamespace] | None = None,
) -> Any:
    """A stand-in for ``files.open_media_stream`` (patch it at that import site).

    Records each open into ``calls`` (url, headers, auth, follow_redirects), then raises
    ``error`` at open when set, else yields ``stream``.
    """
    resolved = stream if stream is not None else FakeStream()

    @asynccontextmanager
    async def _open(
        url: str,
        *,
        headers: Any = None,
        auth: Any = None,
        follow_redirects: bool = False,
    ) -> AsyncIterator[FakeStream]:
        if calls is not None:
            calls.append(SimpleNamespace(url=url, headers=headers, auth=auth, follow_redirects=follow_redirects))
        if error is not None:
            raise error
        yield resolved

    return _open


def signed_interactive_request(payload: dict[str, Any]) -> Request:
    """An interactive-endpoint request carrying ``payload``, signed with :data:`TEST_SIGNING_SECRET`."""
    body = make_interactive_body(payload)
    return make_request(body, signed_headers(body, TEST_SIGNING_SECRET))
