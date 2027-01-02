"""Bind a light stub app before the plugin is imported.

``register``/``inbound`` register on ``tai42_app`` at import time and the send
paths reach clients via ``tai42_app.clients.client_ctx``; a stub bound here (at
collection, before any test imports the plugin) satisfies all three.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlencode

import httpx
import pytest
from pydantic import SecretStr
from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDelivery
from tai42_contract.connectors import (
    ConnectionCredential,
    ConnectionFacts,
    ConnectionRefusal,
    ConnectionSteps,
    ResolvedConnection,
)
from tai42_kit.clients.impl.http import HttpxClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.clients.testing import ClientsByClass
from tai42_kit.conversations.testing import CorrelationStoreRedis, StubChannels, StubConversations
from tai42_kit.plugins.testing import RecordingLifecycle
from tai42_kit.settings import reset_all_settings
from tai42_kit.settings.testing import settings_env_cleared

if TYPE_CHECKING:
    from tai42_channel_twilio.channel import TwilioChannel

#: The deployment's public address and the channel's mount under it.
PUBLIC_BASE_URL = "https://public.example"
MOUNT_BASE = "/api/channels/twilio"

#: The default connection: its id, number and credential.
DEFAULT_CONNECTION_ID = "00000000-0000-4000-8000-000000000001"
DEFAULT_NUMBER = "+15550000001"
DEFAULT_ACCOUNT_SID = "ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
DEFAULT_AUTH_TOKEN = "testtoken"

_CONNECTED_AT = datetime(2026, 1, 1, tzinfo=UTC)


class _StubHttp:
    def __init__(self) -> None:
        self.routes: list[SimpleNamespace] = []
        self.public_base: str | None = PUBLIC_BASE_URL

    def mount_base(self) -> str:
        return MOUNT_BASE

    def public_base_url(self) -> str | None:
        return self.public_base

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


#: The accept options the Twilio door passes, each recorded on every accept.
_ACCEPT_OPTIONS = ("params", "attachments")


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
        own: Any = None,
    ) -> Any:
        self.ingest_calls.append(
            {
                "source": source,
                "kind_hint": kind_hint,
                "declared_mime": declared_mime,
                "filename": filename,
                "declared_size": declared_size,
                "origin": origin,
                "own": own,
            }
        )
        if not self.ingest_results:
            raise AssertionError("_StubMedia: no queued ingest result")
        item = self.ingest_results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _StubConversations(StubConversations):
    """The kit's ``conversations`` stand-in with the Twilio door's accept options and the delivery hold.

    Every ``await_delivery`` lands as ``("await_delivery", provider_message_id)`` on ``events``,
    which the ``fake_httpx`` fixture shares, so a test asserts the hold sits between two sends.
    ``await_delivery_error`` is raised in place of a delivery.
    """

    def __init__(self) -> None:
        super().__init__(accept_options=_ACCEPT_OPTIONS)
        self.await_delivery_calls: list[tuple[str, str]] = []
        self.events: list[tuple[str, str]] = []
        self.await_delivery_error: Exception | None = None

    async def await_delivery(self, channel: str, provider_message_id: str) -> None:
        self.await_delivery_calls.append((channel, provider_message_id))
        self.events.append(("await_delivery", provider_message_id))
        if self.await_delivery_error is not None:
            raise self.await_delivery_error


class StubConnectors:
    """The ``connectors`` facet over the connections a test makes, the default connection standing from the start.

    ``connect`` makes a connection that is served, ``refuse`` has the resolver refuse one with a
    text, and ``remove`` takes one away. Each resolver read is recorded in ``reads`` as ``(member,
    key)`` and each error write in ``errors`` as ``(connection_id, text)``; ``write_failure`` is
    raised by the write when it is set.
    """

    def __init__(self) -> None:
        self.connections: dict[str, ResolvedConnection] = {}
        self.refusals: dict[str, str] = {}
        self.reads: list[tuple[str, str]] = []
        self.errors: list[tuple[str, str]] = []
        self.write_failure: Exception | None = None
        self.steps: dict[str, ConnectionSteps] = {}
        self.connect(DEFAULT_CONNECTION_ID, DEFAULT_NUMBER)

    def connect(
        self,
        connection_id: str,
        number: str,
        *,
        account_sid: str = DEFAULT_ACCOUNT_SID,
        auth_token: str = DEFAULT_AUTH_TOKEN,
        settings: dict[str, Any] | None = None,
    ) -> ResolvedConnection:
        connection = ResolvedConnection(
            id=connection_id,
            connector_id="twilio",
            connector_display_name="Twilio",
            way="paste",
            kind="form",
            owner="alice",
            shared=False,
            account_identity=number,
            details={"account_sid": account_sid},
            settings=settings or {},
            enabled_sub_services=[],
            single=None,
            created_at=_CONNECTED_AT,
            credential_written_at=_CONNECTED_AT,
            credential=ConnectionCredential(
                fields={
                    "account_sid": SecretStr(account_sid),
                    "auth_token": SecretStr(auth_token),
                    "from_number": SecretStr(number),
                }
            ),
        )
        self.connections[connection_id] = connection
        return connection

    def refuse(self, connection_id: str, text: str) -> None:
        self.refusals[connection_id] = text

    def remove(self, connection_id: str) -> None:
        del self.connections[connection_id]

    def register_connection_steps(self, connector_id: str, steps: ConnectionSteps) -> None:
        self.steps[connector_id] = steps

    async def resolve_by_account(
        self, connector_id: str, account_identity: str
    ) -> ResolvedConnection | ConnectionRefusal | None:
        self.reads.append(("resolve_by_account", account_identity))
        for connection in self.connections.values():
            if (connection.connector_id, connection.account_identity) == (connector_id, account_identity):
                return self._answer(connection)
        return None

    async def resolve_by_id(self, connection_id: str) -> ResolvedConnection | ConnectionRefusal | None:
        self.reads.append(("resolve_by_id", connection_id))
        connection = self.connections.get(connection_id)
        return None if connection is None else self._answer(connection)

    async def list_connections(self, connector_id: str) -> list[ConnectionFacts]:
        return [self._facts(c) for c in self.connections.values() if c.connector_id == connector_id]

    async def write_error(self, connection_id: str, text: str) -> None:
        self.errors.append((connection_id, text))
        if self.write_failure is not None:
            raise self.write_failure

    def _answer(self, connection: ResolvedConnection) -> ResolvedConnection | ConnectionRefusal:
        text = self.refusals.get(connection.id)
        return connection if text is None else ConnectionRefusal(text)

    def _facts(self, connection: ResolvedConnection) -> ConnectionFacts:
        refusal = self.refusals.get(connection.id)
        return ConnectionFacts(
            owner=connection.owner,
            connection_id=connection.id,
            connector_id=connection.connector_id,
            connector_display_name=connection.connector_display_name,
            way=connection.way,
            kind=connection.kind,
            account_identity=connection.account_identity,
            details=connection.details,
            state="connected" if refusal is None else "error",
            state_text=refusal,
            single=None,
            created_at=connection.created_at,
            credential_written_at=connection.credential_written_at,
        )


class _StubApp:
    def __init__(self) -> None:
        self.channels = StubChannels()
        self.clients = ClientsByClass()
        self.http = _StubHttp()
        self.conversations = _StubConversations()
        self.media = _StubMedia()
        self.connectors = StubConnectors()
        self.lifecycle = RecordingLifecycle()


_stub_app = _StubApp()
tai42_app.bind(_stub_app)
# The doors register on the bound handle as their module loads.
import_module("tai42_channel_twilio.inbound")


class FakeHttpx:
    """Records every ``post`` and ``get`` call and replays queued responses (or raises queued exceptions)."""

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
        return self._next("post")

    async def get(self, url: str, *, auth: tuple[str, str] | None = None) -> httpx.Response:
        self.events.append(("http_get", url))
        self.calls.append({"url": url, "auth": auth})
        return self._next("get")

    def _next(self, method: str) -> httpx.Response:
        if not self.responses:
            raise AssertionError(f"FakeHttpx: no queued response for {method}")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeRedis(CorrelationStoreRedis):
    """The correlation store's Redis, running the store's first-receipt script too."""

    def __init__(self, events: list[tuple[str, str]] | None = None) -> None:
        from tai42_channel_twilio.correlation import _FIRST_RECEIVED_LUA

        super().__init__(events)
        self.scripts[_FIRST_RECEIVED_LUA] = self._first_received

    def _first_received(self, numkeys: int, *keys_and_args: Any) -> str:
        """The store's first-receipt record: ``SET NX EX`` the receipt time, then return what is stored."""
        self.events.append(("redis_eval", keys_and_args[0]))
        (key,), (received_ms, ttl_seconds) = keys_and_args[:numkeys], keys_and_args[numkeys:]
        if key not in self.store:
            self.store[key] = received_ms
            self.ttls[key] = int(ttl_seconds)
        return self.store[key]


@pytest.fixture
def stub_app() -> Iterator[_StubApp]:
    channels = _stub_app.channels
    channels.reset()
    yield _stub_app
    _stub_app.clients.by_class.clear()
    _stub_app.clients.openings.clear()
    _stub_app.conversations = _StubConversations()
    _stub_app.media = _StubMedia()
    _stub_app.connectors = StubConnectors()
    _stub_app.http.public_base = PUBLIC_BASE_URL
    channels.reset()


_ENV_VARS = (
    "CHANNEL_TWILIO_DEFAULT_CONNECTION",
    "CHANNEL_TWILIO_ALLOWED_RECIPIENTS",
    "CHANNEL_TWILIO_DEFAULT_RECIPIENT",
    "CHANNEL_TWILIO_API_BASE_URL",
    "CHANNEL_TWILIO_REDIS_URL",
    "CHANNEL_TWILIO_HTTP_TIMEOUT_SECONDS",
    "CHANNEL_TWILIO_DEDUPE_TTL",
)


@pytest.fixture
def twilio_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("CHANNEL_TWILIO_DEFAULT_CONNECTION", DEFAULT_CONNECTION_ID)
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
def no_twilio_env() -> Iterator[None]:
    """No ``CHANNEL_TWILIO_*`` env at all, settings caches reset before and
    after — the unconfigured/fail-closed branches."""
    with settings_env_cleared(_ENV_VARS):
        yield


@pytest.fixture
def fake_httpx(stub_app: _StubApp) -> FakeHttpx:
    fake = FakeHttpx()
    stub_app.conversations.events = fake.events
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
def connectors(stub_app: _StubApp) -> StubConnectors:
    return stub_app.connectors


@pytest.fixture
def channels(stub_app: _StubApp) -> StubChannels:
    return stub_app.channels


def post_route_handler(stub_app: _StubApp, path: str) -> Callable[..., Awaitable[Response]]:
    """The handler of the one route at ``path``: a public POST route."""
    routes = [route for route in stub_app.http.routes if route.path == path]
    assert len(routes) == 1
    route = routes[0]
    assert route.methods == ["POST"]
    assert route.authed is None
    return route.handler


@pytest.fixture
def handler(stub_app: _StubApp) -> Callable[..., Awaitable[Response]]:
    """The handler of the inbound message route."""
    return post_route_handler(stub_app, "/inbound")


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


def make_channel() -> TwilioChannel:
    """The channel as it registers, its routes under ``MOUNT_BASE``."""
    from tai42_channel_twilio.channel import TwilioChannel

    return TwilioChannel(mount_base=MOUNT_BASE)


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

    ``path`` is the path as sent: the scope holds it decoded, and as it is in ``raw_path``.
    ``chunks`` overrides the single-message body stream (for the bounded-read
    test, which needs the body delivered in pieces).
    """
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": unquote(path),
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
