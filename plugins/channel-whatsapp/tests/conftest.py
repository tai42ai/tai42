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
from importlib import import_module
from types import SimpleNamespace
from typing import Any, Literal

import httpx
import pytest
from pydantic import SecretStr
from redis.exceptions import LockNotOwnedError
from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.app import tai42_app
from tai42_contract.app.facets.routing import HostedUiPaths
from tai42_contract.channels import ChannelDelivery
from tai42_contract.connectors.models import (
    ConnectionCredential,
    ConnectionFacts,
    ConnectionRefusal,
    ConnectionState,
    ResolvedConnection,
)
from tai42_contract.connectors.service import ConnectionConflictError
from tai42_contract.connectors.steps import ConnectionSteps
from tai42_contract.interactions import FormReactionEvent, FormShapeError, QuestionFormat
from tai42_kit.clients.impl.http import HttpxClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.clients.testing import ClientsByClass, queued_response
from tai42_kit.conversations.testing import CorrelationStoreRedis, StubChannels, StubConversations
from tai42_kit.plugins.testing import RecordingLifecycle
from tai42_kit.settings import reset_all_settings
from tai42_kit.settings.testing import settings_env_cleared

from tai42_channel_whatsapp.connection import SendingNumber
from tai42_channel_whatsapp.correlation import reserve_pending
from tai42_channel_whatsapp.deployment import keep_mount_base
from tai42_channel_whatsapp.flows import build_form_flow
from tai42_channel_whatsapp.flows_components import payload_labels

# The number the default connection stands for.
CONNECTION_ID = "00000000-0000-4000-8000-000000000001"
PHONE_NUMBER_ID = "10000000000001"
WABA_ID = "WABA-100"
ACCESS_TOKEN = "test-access-token"

MOUNT_BASE = "/api/channels/whatsapp"
PUBLIC_URL = "https://app.example"


class _StubHttp:
    """The ``http`` facet: registered routes, the mount base, and the public address a test may unset."""

    def __init__(self) -> None:
        self.routes: list[SimpleNamespace] = []
        self.public_url: str | None = PUBLIC_URL

    def mount_base(self) -> str:
        return MOUNT_BASE

    def public_base_url(self) -> str | None:
        return self.public_url

    def hosted_ui(self) -> HostedUiPaths:
        return HostedUiPaths(
            login_path="/login",
            claim_fragment_key="claim",
            invite_query_key="invite",
            oauth_callback_path="/oauth/callback",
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


# The platform's own text of each reply this channel draws, by code.
_PLATFORM_REPLIES = {
    "question_unavailable": "This question is no longer available.",
    "form_refused": "Invalid submission, please check your answers. {fields}",
    "form_update_failed": "Sorry, this form could not be updated right now. Please try again.",
    "answer_rejected": "Sorry, that didn't match what the question expects. {reason} Please try again.",
    "answer_rejected_final": "Sorry, that answer wasn't accepted and this question is now closed. {reason}",
    "no_reason_retry": "The answer wasn't in the expected format.",
    "no_reason_final": "The answer wasn't accepted.",
    "field_required": "This field is required",
    "field_format_email": "Enter a valid email address",
    "field_minimum": "Enter a number of at least {min}",
    "field_min_items": "Choose at least {min} options",
    "field_enum": "Choose one of the offered options",
    "field_min_date": "Choose a date on or after {min}",
    "field_max_date": "Choose a date on or before {max}",
    "field_range_order": "The end date must be on or after the start date",
    "field_range_order_time": "The end time must be on or after the start time",
    "field_range_span_min": "Choose at least {min} days",
}


class _Replies:
    """One conversation's replies: the route's own ``texts`` over the platform's and the channel's."""

    def __init__(self, texts: Mapping[str, str]) -> None:
        from tai42_channel_whatsapp.channel.adapter import WhatsAppChannel

        own = {declaration.code: str(declaration.default) for declaration in WhatsAppChannel.reply_texts}
        self._texts = {**_PLATFORM_REPLIES, **own, **texts}

    def text(self, code: str, **tokens: str | float) -> str:
        text = self._texts[code]
        for token, value in tokens.items():
            text = text.replace(f"{{{token}}}", str(value))
        return text.rstrip()


class _StubConversations(StubConversations):
    """The kit's ``conversations`` stand-in with the WhatsApp door's accept options, its delivery hold,
    its recorded sends and its conversations' replies.

    ``routes`` holds the texts each sending number's route sets, by code and language; ``languages`` the
    language of each person's conversation, English where it names none. Every draw is kept on
    ``reply_texts_calls`` as ``(our_identity, client_address)``.

    Every ``await_delivery`` call is kept on ``await_delivery_calls`` as ``(channel,
    provider_message_id)`` and lands as ``("await_delivery", provider_message_id)`` on ``events``;
    the ``fake_httpx`` fixture shares its own log here so a test asserts the hold sits between two
    sends. ``await_delivery_error`` raises in place of a FAILED receipt. ``send_recorded`` runs the
    plugin's send and records the call beside the outcome it returned (or the error it raised).
    """

    def __init__(self) -> None:
        super().__init__(accept_options=("params", "form", "attachments", "location", "form_tag"))
        self.send_recorded_calls: list[dict[str, Any]] = []
        self.await_delivery_calls: list[tuple[str, str]] = []
        self.events: list[tuple[str, str]] = []
        self.await_delivery_error: Exception | None = None
        self.routes: dict[str, dict[str, dict[str, str]]] = {}
        self.languages: dict[str, str] = {}
        self.reply_texts_calls: list[tuple[str | None, str | None]] = []

    async def reply_texts(
        self, *, channel: str, our_identity: str | None, client_address: str | None, inbound_locale: str | None
    ) -> _Replies:
        assert channel == "whatsapp"
        self.reply_texts_calls.append((our_identity, client_address))
        language = self.languages.get(client_address or "", "en")
        route = self.routes.get(our_identity or "", {})
        return _Replies({code: texts[language] for code, texts in route.items() if language in texts})

    async def await_delivery(self, channel: str, provider_message_id: str) -> None:
        self.await_delivery_calls.append((channel, provider_message_id))
        self.events.append(("await_delivery", provider_message_id))
        if self.await_delivery_error is not None:
            raise self.await_delivery_error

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


def make_connection(
    connection_id: str = CONNECTION_ID,
    phone_number_id: str = PHONE_NUMBER_ID,
    *,
    waba_id: str = WABA_ID,
    access_token: str = ACCESS_TOKEN,
    state: ConnectionState = "connected",
    settings: dict[str, Any] | None = None,
) -> ResolvedConnection:
    """One WhatsApp number's connection as the resolver hands it out."""
    made_at = datetime(2026, 1, 1, tzinfo=UTC)
    return ResolvedConnection(
        id=connection_id,
        connector_id="whatsapp",
        connector_display_name="WhatsApp",
        way="paste",
        kind="form",
        owner="alice",
        shared=False,
        account_identity=phone_number_id,
        details={"waba_id": waba_id, "display_phone_number": "+1 555-111-2222"},
        settings=settings or {},
        enabled_sub_services=[],
        state=state,
        state_text="refused by the service" if state == "error" else None,
        single=None,
        created_at=made_at,
        credential_written_at=made_at,
        credential=ConnectionCredential(
            fields={"access_token": SecretStr(access_token), "pin": SecretStr("123456")},
        ),
    )


class _StubConnectors:
    """The ``connectors`` facet over the connections a test holds; :func:`make_connection`'s stands from the start.

    ``hold`` adds or replaces a connection and ``drop`` removes one; ``refuse`` makes the resolvers
    refuse one with a text, its facts still listed. A ``revoked`` connection takes no error write and
    is no account's connection. Every read lands in ``reads`` as ``(<method>, <argument>)``, every
    error write in ``error_writes`` as ``(<connection id>, <text>)``.
    """

    def __init__(self) -> None:
        self.held: dict[str, ResolvedConnection] = {}
        self.refusals: dict[str, str] = {}
        self.reads: list[tuple[Literal["account", "id", "list"], str]] = []
        self.error_writes: list[tuple[str, str]] = []
        self.registered_steps: dict[str, ConnectionSteps] = {}
        self.hold(make_connection())

    def hold(self, connection: ResolvedConnection) -> None:
        self.held[connection.id] = connection

    def drop(self, connection_id: str) -> None:
        del self.held[connection_id]

    def refuse(self, connection_id: str, text: str) -> None:
        self.refusals[connection_id] = text

    def register_connection_steps(self, connector_id: str, steps: ConnectionSteps) -> None:
        self.registered_steps[connector_id] = steps

    def _served(self, connection: ResolvedConnection | None) -> ResolvedConnection | ConnectionRefusal | None:
        if connection is not None and connection.id in self.refusals:
            return ConnectionRefusal(self.refusals[connection.id])
        return connection

    async def resolve_by_account(
        self, connector_id: str, account_identity: str
    ) -> ResolvedConnection | ConnectionRefusal | None:
        self.reads.append(("account", account_identity))
        for connection in self.held.values():
            named = (connection.connector_id, connection.account_identity) == (connector_id, account_identity)
            if named and connection.state != "revoked":
                return self._served(connection)
        return None

    async def resolve_by_id(self, connection_id: str) -> ResolvedConnection | ConnectionRefusal | None:
        self.reads.append(("id", connection_id))
        return self._served(self.held.get(connection_id))

    async def list_connections(self, connector_id: str) -> list[ConnectionFacts]:
        self.reads.append(("list", connector_id))
        return [
            ConnectionFacts(
                connection_id=connection.id,
                connector_id=connection.connector_id,
                connector_display_name=connection.connector_display_name,
                way=connection.way,
                kind=connection.kind,
                owner=connection.owner,
                account_identity=connection.account_identity,
                details=connection.details,
                state=connection.state,
                state_text=connection.state_text,
                single=connection.single,
                created_at=connection.created_at,
                credential_written_at=connection.credential_written_at,
            )
            for connection in self.held.values()
            if connection.connector_id == connector_id
        ]

    async def write_error(self, connection_id: str, text: str) -> None:
        if self.held[connection_id].state == "revoked":
            raise ConnectionConflictError(f"connection {connection_id} is revoked")
        self.error_writes.append((connection_id, text))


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
        self.channels = StubChannels()
        self.clients = ClientsByClass()
        self.http = _StubHttp()
        self.conversations = _StubConversations()
        self.media = _StubMedia()
        self.interactions = _StubInteractions()
        self.connectors = _StubConnectors()
        self.lifecycle = RecordingLifecycle()


_stub_app = _StubApp()
tai42_app.bind(_stub_app)
keep_mount_base(MOUNT_BASE)
# The doors register on the bound handle as their modules load.
import_module("tai42_channel_whatsapp.inbound")
import_module("tai42_channel_whatsapp.signup_page")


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


class FakeRedis(CorrelationStoreRedis):
    """The correlation store's Redis, with its locks."""

    def __init__(self, events: list[tuple[str, str]] | None = None) -> None:
        super().__init__(events)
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
        blocking_timeout: float | None = None,
    ) -> FakeRedisLock:
        lock = FakeRedisLock(self, name, timeout, blocking_timeout)
        self.locks.append(lock)
        return lock


@pytest.fixture
def stub_app() -> Iterator[_StubApp]:
    channels = _stub_app.channels
    channels.reset()
    yield _stub_app
    _stub_app.clients.by_class.clear()
    _stub_app.clients.openings.clear()
    _stub_app.conversations = _StubConversations()
    _stub_app.media = _StubMedia()
    _stub_app.interactions = _StubInteractions()
    _stub_app.connectors = _StubConnectors()
    _stub_app.http.public_url = PUBLIC_URL
    channels.reset()


@pytest.fixture
def channels(stub_app: _StubApp) -> StubChannels:
    return stub_app.channels


_ENV_VARS = (
    "CHANNEL_WHATSAPP_APP_ID",
    "CHANNEL_WHATSAPP_APP_SECRET",
    "CHANNEL_WHATSAPP_VERIFY_TOKEN",
    "CHANNEL_WHATSAPP_API_BASE_URL",
    "CHANNEL_WHATSAPP_SIGNUP_CONFIG_ID",
    "CHANNEL_WHATSAPP_DEFAULT_CONNECTION",
    "CHANNEL_WHATSAPP_ALLOWED_RECIPIENTS",
    "CHANNEL_WHATSAPP_REDIS_URL",
    "CHANNEL_WHATSAPP_HTTP_TIMEOUT_SECONDS",
    "CHANNEL_WHATSAPP_DEDUPE_TTL",
)

# Test fixtures shared across suites.
APP_SECRET = "test-app-secret"
VERIFY_TOKEN = "test-verify-token"
WA_ID = "15559990001"
ALLOWED_A = "15551230001"
ALLOWED_B = "15551230002"


@pytest.fixture
def whatsapp_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("CHANNEL_WHATSAPP_APP_SECRET", APP_SECRET)
    monkeypatch.setenv("CHANNEL_WHATSAPP_VERIFY_TOKEN", VERIFY_TOKEN)
    monkeypatch.setenv("CHANNEL_WHATSAPP_DEFAULT_CONNECTION", CONNECTION_ID)
    monkeypatch.setenv("CHANNEL_WHATSAPP_ALLOWED_RECIPIENTS", f"{ALLOWED_A},{ALLOWED_B}")
    monkeypatch.setenv("CHANNEL_WHATSAPP_REDIS_URL", "redis://test/0")
    # The cached settings singletons must never leak a previous test's env.
    reset_all_settings()
    yield
    reset_all_settings()


@pytest.fixture
def number() -> SendingNumber:
    """The default connection's number, as a call from it carries it."""
    return SendingNumber(
        connection_id=CONNECTION_ID,
        phone_number_id=PHONE_NUMBER_ID,
        waba_id=WABA_ID,
        access_token=SecretStr(ACCESS_TOKEN),
    )


@pytest.fixture
def no_whatsapp_env() -> Iterator[None]:
    """No ``CHANNEL_WHATSAPP_*`` env at all, settings caches reset before and
    after — the unconfigured/fail-closed branches."""
    with settings_env_cleared(_ENV_VARS):
        yield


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
    payload: dict[str, Any] | list[Any],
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
        "level": {"type": "integer"},
        "ratio": {"type": "number"},
        "agree": {"type": "boolean"},
    },
    "required": ["note"],
}
_TWO_FIELD_FORM_SCHEMA = {
    "type": "object",
    "properties": {"note": {"type": "string"}, "level": {"type": "integer"}},
    "required": ["note"],
}

_FORM_QUESTION = "Deploy to prod?"


def route_at(stub_app: _StubApp, path: str) -> Any:
    """The one route registered at ``path``; none or several fail."""
    routes = [route for route in stub_app.http.routes if route.path == path]
    assert len(routes) == 1
    return routes[0]


@pytest.fixture
def handler(stub_app: _StubApp) -> Callable[..., Awaitable[Response]]:
    route = route_at(stub_app, _PATH)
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
    """A Cloud-API accept carrying one message id and the recipient: a number's ``wa_id``, an id's ``user_id``."""
    echoed = "user_id" if "." in wa_id else "wa_id"
    return queued_response(200, json={"contacts": [{"input": wa_id, echoed: wa_id}], "messages": [{"id": wamid}]})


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
    return queued_response(200, json={"data": list(flows), "paging": paging})


def _flow_created(flow_id: str) -> httpx.Response:
    """A Cloud-API create answer for a Flow."""
    return queued_response(200, json={"id": flow_id})


def _published() -> httpx.Response:
    """A Cloud-API publish ack."""
    return queued_response(200, json={"success": True})


def _flow_cache_key(schema_hash: str, endpoint_uri: str | None = None) -> str:
    """The flow-id cache key of the published Flow."""
    return f"channel:whatsapp:flow:{WABA_ID}:{expected_flow_identity(schema_hash, endpoint_uri)}"


def _flow_schema_cache_key(schema_hash: str) -> str:
    """The schema sidecar key stored beside the published Flow's id."""
    return f"channel:whatsapp:flow-schema:{schema_hash}"


def _flow_lock_key(schema_hash: str) -> str:
    """The lock key a send holds while it resolves the Flow to publish."""
    return f"channel:whatsapp:flow-lock:{WABA_ID}:{expected_flow_identity(schema_hash)}"


def _seed_flow_cache(
    fake_redis: FakeRedis, schema: dict[str, Any] = _FORM_SCHEMA, *, flow_id: str = "flow-cached", **flow: Any
) -> str:
    """The published-flow cache entry a form send over ``schema`` left behind; ``flow`` carries the
    rest of the Flow's inputs (``build_form_flow``'s keywords). Returns the Flow's schema hash."""
    _, schema_hash = build_form_flow(schema, **flow)
    fake_redis.store[_flow_cache_key(schema_hash)] = flow_id
    return schema_hash


def _set_stored_rejections(fake_redis: FakeRedis, rejections: int) -> None:
    """Rewrite the pending form record's rejection counter in place (drive the cap)."""
    data = json.loads(fake_redis.store[_PENDING_KEY])
    data["rejections"] = rejections
    fake_redis.store[_PENDING_KEY] = json.dumps(data)


def _flow_accepted(wamid: str = "wamid.RESEND") -> httpx.Response:
    """A Cloud-API accept for a re-sent Flow message."""
    return _accepted(wamid, WA_ID)


# --- The phone side of a rendered Flow screen -------------------------------------

_REFERENCE = re.compile(r"\$\{(form|data)\.(\w+)\}")


def _read(match: re.Match[str], entered: Mapping[str, Any], data: Mapping[str, Any]) -> Any:
    return (entered if match.group(1) == "form" else data).get(match.group(2), "")


def _side(side: str, entered: Mapping[str, Any], data: Mapping[str, Any]) -> Any:
    if side == "''":
        return ""
    match = _REFERENCE.fullmatch(side)
    assert match is not None, side
    return _read(match, entered, data)


def _drawn_names(node: object, entered: Mapping[str, Any], data: Mapping[str, Any], out: set[str]) -> None:
    # The control names the phone draws: an ``If`` branch only when its one ``<reference> == <reference>``
    # (or ``!= ''``) comparison holds for the entered values and the screen's data.
    if isinstance(node, list):
        for item in node:
            _drawn_names(item, entered, data, out)
    elif isinstance(node, dict):
        if node.get("type") == "If":
            controller, operator, compared = node["condition"].split(" ", 2)
            sides = [_side(side, entered, data) for side in (controller, compared)]
            if (sides[0] == sides[1]) == (operator == "=="):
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


def form_delivery(schema: dict[str, Any], **overrides: Any) -> Any:
    """A form-answer delivery over ``schema``, with ``overrides`` applied."""
    fields = {"answer_format": "form", "schema": schema, "question": "Please fill this in."}
    fields.update(overrides)
    return make_delivery(**fields)


def ask_token(question: str) -> str:
    """The token of the form asked as ``question`` in the test pair's conversation."""
    return f"tai42-f:{PHONE_NUMBER_ID}:{WA_ID}:{question}"


def notice_token(schema_hash: str, *rest: str) -> str:
    """The token of an ask-less form sent in the test pair's conversation."""
    return ":".join(("tai42-nf", PHONE_NUMBER_ID, WA_ID, schema_hash, *(rest or ("nonce1",))))


async def cache_form(question: str, form: Any) -> None:
    """Cache ``form`` under ``question`` for five minutes."""
    from tai42_channel_whatsapp.endpoint_form_sidecar import cache_endpoint_form

    await cache_endpoint_form(question, form, datetime.now(UTC) + timedelta(minutes=5))
