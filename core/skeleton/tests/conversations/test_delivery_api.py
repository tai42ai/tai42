"""Per-message api-door delivery: the REAL signed callback POST against a local httpx transport,
the retry/backoff under the delivery lease, and the poll-only route that delivers without a POST.

The signed callback runs the actual request the executor builds, so the body and header asserted
are the ones a receiver would recompute the HMAC over."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time

import httpx
import pytest
from tai42_contract.conversations import AnswerPart, ApiConversationRoute, ConversationRoute
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.pair_code_mask import PAIR_CODE_MASK, masked_part
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings

from .conftest import FakeManager, _accepting_callback, create_record, serve_routes
from .delivery_harness import (
    delivery_claim,
    delivery_redis,
    delivery_settings_env,
    expire_delivery_claim,
    forget_record_before,
    stored_record,
)
from .fake_record_redis import FakeRecordRedis

pytestmark = pytest.mark.usefixtures(delivery_redis.__name__, delivery_settings_env.__name__)


@pytest.fixture
def store(delivery_redis: FakeRecordRedis, monkeypatch: pytest.MonkeyPatch) -> ConversationRecordStore:
    serve_routes(monkeypatch)
    return ConversationRecordStore(ConversationsSettings())


_CALLBACK_URL = "https://cb.example/hook"
_CALLBACK_SECRET = "sec-1"


def _api_route() -> ConversationRoute:
    return ApiConversationRoute(
        owner="svc",
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="echo",
        runs_as="svc",
        callback_url=_CALLBACK_URL,
        callback_secret=_CALLBACK_SECRET,
        runs_as_fingerprint="fp-1",
    )


def _api_record(message_id: str, answer: str) -> ConversationRecord:
    now = time.time()
    return ConversationRecord(
        message_id=message_id,
        route_name="chat",
        door="api:conversations-messages",
        thread_id="bridge:chat:alice/user-7",
        client_address="alice/user-7",
        caller_principal="alice",
        callback_url=_CALLBACK_URL,
        origin="client",
        inbound_text=f"ask {message_id}",
        answer_status="answered",
        answer=answer,
        created_at=now,
        updated_at=now,
    )


def _wire_callback(monkeypatch, handler) -> tuple[list[httpx.Request], list[dict]]:
    """Drive the REAL ``_post_callback`` against a local transport, so the request the
    executor actually builds is what is asserted. Returns the requests it made and the
    kwargs it constructed its client with."""
    monkeypatch.setattr(delivery_module, "get_conversations_manager", lambda: FakeManager(_api_route()))
    requests: list[httpx.Request] = []
    client_kwargs: list[dict] = []
    real_client = httpx.AsyncClient

    async def _handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return await handler(request)

    def _client(**kwargs):
        client_kwargs.append(kwargs)
        return real_client(transport=httpx.MockTransport(_handle), **kwargs)

    monkeypatch.setattr(delivery_api_module.httpx, "AsyncClient", _client)
    return requests, client_kwargs


async def test_a_callback_timeout_at_or_above_the_lease_is_refused(monkeypatch):
    """A callback POST bounded at or above the lease can still be in flight after the sweep
    has re-claimed the record, which re-POSTs the identical signed callback — a duplicate
    delivery to the external receiver."""
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_CALLBACK_TIMEOUT_SECONDS", "120")
    with pytest.raises(ValueError, match="DELIVERY_CALLBACK_TIMEOUT_SECONDS"):
        ConversationsSettings()


async def test_the_callback_post_is_signed_under_the_rows_secret(monkeypatch, delivery_redis, store):
    """The whole point of the api door: a receiver recomputes the HMAC over the RAW BODY it
    received and compares it against the header the executor sent."""
    await create_record(store, _api_record("m-api", "the answer"))
    record = await stored_record(store, "m-api")

    async def _ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    requests, client_kwargs = _wire_callback(monkeypatch, _ok)
    assert await store.claim_delivery("m-api", time.time(), "worker-1", 120) == 1
    await delivery_api_module._deliver_api(store, record, "worker-1", store.settings)

    assert len(requests) == 1
    sent = requests[0]
    assert sent.method == "POST"
    assert str(sent.url) == _CALLBACK_URL
    # The executor serializes with ``exclude_none=True`` (so a silent answer and a
    # single-message answer's null ``parts`` never ride the wire), and this asserts exactly
    # the body it built.
    assert sent.content == record.answer_payload().model_dump_json(exclude_none=True).encode()
    assert sent.headers["Content-Type"] == "application/json"

    signature = sent.headers["X-Tai-Signature"]
    expected = "sha256=" + hmac.new(_CALLBACK_SECRET.encode(), sent.content, hashlib.sha256).hexdigest()
    assert hmac.compare_digest(signature, expected)
    forged = "sha256=" + hmac.new(b"wrong-secret", sent.content, hashlib.sha256).hexdigest()
    assert not hmac.compare_digest(signature, forged)

    # The callback is bounded and takes no proxy/CA configuration from the environment.
    assert client_kwargs == [{"timeout": ConversationsSettings().delivery_callback_timeout_seconds, "trust_env": False}]
    assert (await stored_record(store, "m-api")).delivery_status is DeliveryStatus.DELIVERED


async def test_the_callback_timeout_comes_from_settings(monkeypatch, delivery_redis, store):
    """The POST is bounded by ``delivery_callback_timeout_seconds``, not a hardcoded
    constant: an operator lowering it below the lease is honoured on the wire. Reverting
    ``_deliver_api`` to a fixed timeout leaves the client built with 15 and reddens this."""
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_CALLBACK_TIMEOUT_SECONDS", "7")
    store = ConversationRecordStore(ConversationsSettings())
    await create_record(store, _api_record("m-timeout", "the answer"))

    async def _ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    _, client_kwargs = _wire_callback(monkeypatch, _ok)
    assert await store.claim_delivery("m-timeout", time.time(), "worker-1", 120) == 1
    await delivery_api_module._deliver_api(store, await stored_record(store, "m-timeout"), "worker-1", store.settings)

    assert client_kwargs == [{"timeout": 7.0, "trust_env": False}]
    assert (await stored_record(store, "m-timeout")).delivery_status is DeliveryStatus.DELIVERED


async def test_a_slow_callback_is_bounded_by_the_total_deadline_not_left_in_flight(monkeypatch, delivery_redis, store):
    """A receiver that answers slower than the timeout is cut off as a retryable non-2xx, so a
    POST cannot outlive the lease and a sweep re-claim cannot double-deliver. The bound is the
    total request time, not httpx's per-phase timeout: reverting to the plain httpx timeout (no
    asyncio.timeout wall) leaves this POST in flight and hangs the test past the deadline."""
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_CALLBACK_TIMEOUT_SECONDS", "0.05")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_BACKOFF_BASE_SECONDS", "0.01")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_BACKOFF_MAX_SECONDS", "0.01")
    store = ConversationRecordStore(ConversationsSettings())
    await create_record(store, _api_record("m-slow", "the answer"))

    async def _slow_then_ok(request: httpx.Request) -> httpx.Response:
        if len(requests) == 1:
            await asyncio.sleep(5)  # far past the 0.05s total deadline
        return httpx.Response(200)

    requests, _ = _wire_callback(monkeypatch, _slow_then_ok)
    assert await store.claim_delivery("m-slow", time.time(), "worker-1", 120) == 1
    async with asyncio.timeout(WAIT_TIMEOUT_S):  # the fix bounds the POST; without it this test would hang
        await delivery_api_module._deliver_api(store, await stored_record(store, "m-slow"), "worker-1", store.settings)

    assert len(requests) == 2  # the slow first POST was cut off and retried
    assert (await stored_record(store, "m-slow")).delivery_status is DeliveryStatus.DELIVERED


async def test_a_transport_failure_is_retried_rather_than_raised(monkeypatch, delivery_redis, store):
    """A connection reset is a retryable non-2xx, not an exception that strands the record:
    the record must still reach a terminal state on the next attempt."""
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_BACKOFF_BASE_SECONDS", "0.01")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_BACKOFF_MAX_SECONDS", "0.01")
    store = ConversationRecordStore(ConversationsSettings())
    await create_record(store, _api_record("m-blip", "the answer"))

    async def _reset_then_accept(request: httpx.Request) -> httpx.Response:
        if len(requests) == 1:
            raise httpx.ConnectError("connection reset", request=request)
        return httpx.Response(200)

    requests, _ = _wire_callback(monkeypatch, _reset_then_accept)
    assert await store.claim_delivery("m-blip", time.time(), "worker-1", 120) == 1
    await delivery_api_module._deliver_api(store, await stored_record(store, "m-blip"), "worker-1", store.settings)

    assert len(requests) == 2
    assert (await stored_record(store, "m-blip")).delivery_status is DeliveryStatus.DELIVERED


async def test_the_api_retry_extends_the_lease_over_its_own_backoff(monkeypatch, delivery_redis, store):
    """The backoff is dead time the record must stay claimed through, so the refresh leases
    it for the backoff PLUS a full lease — a plain lease could lapse mid-sleep."""
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_BACKOFF_BASE_SECONDS", "0.5")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_BACKOFF_MAX_SECONDS", "0.5")
    settings = ConversationsSettings()
    store = ConversationRecordStore(settings)
    await create_record(store, _api_record("m-backoff", "the answer"))
    observed: list[float] = []

    async def _refuse_then_accept(request: httpx.Request) -> httpx.Response:
        if len(requests) == 1:
            observed.append(time.time())
            return httpx.Response(500)
        observed.append(delivery_claim(delivery_redis, "m-backoff")[1])
        return httpx.Response(200)

    requests, _ = _wire_callback(monkeypatch, _refuse_then_accept)
    assert await store.claim_delivery("m-backoff", time.time(), "worker-1", 120) == 1
    await delivery_api_module._deliver_api(store, await stored_record(store, "m-backoff"), "worker-1", store.settings)

    first_post, expiry = observed
    assert expiry >= first_post + 0.5 + settings.delivery_claim_lease_seconds


async def test_the_api_retry_stops_when_it_loses_the_lease_during_backoff(monkeypatch, delivery_redis, store):
    """Another worker takes the record over while this one is holding a 500. It must not
    wake up and POST a SECOND callback the caller's endpoint has already been sent."""
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_BACKOFF_BASE_SECONDS", "0.01")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_BACKOFF_MAX_SECONDS", "0.01")
    store = ConversationRecordStore(ConversationsSettings())
    await create_record(store, _api_record("m-taken", "the answer"))

    async def _refuse_and_hand_over(request: httpx.Request) -> httpx.Response:
        expire_delivery_claim(delivery_redis, "m-taken")
        assert await store.claim_delivery("m-taken", time.time(), "worker-2", 120) == 1
        return httpx.Response(500)

    requests, _ = _wire_callback(monkeypatch, _refuse_and_hand_over)
    assert await store.claim_delivery("m-taken", time.time(), "worker-1", 120) == 1
    await delivery_api_module._deliver_api(store, await stored_record(store, "m-taken"), "worker-1", store.settings)

    assert len(requests) == 1
    assert (await stored_record(store, "m-taken")).delivery_status is DeliveryStatus.PENDING_DELIVERY
    assert delivery_claim(delivery_redis, "m-taken")[0] == "worker-2"


def _no_callback_api_route() -> ConversationRoute:
    return ApiConversationRoute(
        owner="svc",
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="echo",
        runs_as="svc",
        callback_url=None,
        callback_secret=None,
        runs_as_fingerprint="fp-1",
    )


def _no_callback_api_record(message_id: str, answer: str) -> ConversationRecord:
    now = time.time()
    return ConversationRecord(
        message_id=message_id,
        route_name="chat",
        door="api:conversations-messages",
        thread_id="bridge:chat:alice/user-7",
        client_address="alice/user-7",
        caller_principal="alice",
        callback_url=None,
        origin="client",
        inbound_text=f"ask {message_id}",
        answer_status="answered",
        answer=answer,
        created_at=now,
        updated_at=now,
    )


async def test_a_no_callback_api_record_delivers_readable_without_a_post(monkeypatch, delivery_redis, store):
    """An api route that declares no callback serves its answer from the poll door, so
    delivery is terminal the moment the outcome is written: the record goes DELIVERED, no
    callback is POSTed, and no send attempt is spent."""
    await create_record(store, _no_callback_api_record("m-poll", "the answer"))
    posted: list = []

    monkeypatch.setattr(delivery_module, "get_conversations_manager", lambda: FakeManager(_no_callback_api_route()))
    monkeypatch.setattr(delivery_module, "_post_callback", _accepting_callback(posted))
    assert await store.claim_delivery("m-poll", time.time(), "worker-1", 120) == 1
    await delivery_api_module._deliver_api(store, await stored_record(store, "m-poll"), "worker-1", store.settings)

    assert posted == []  # no callback attempt
    delivered = await stored_record(store, "m-poll")
    assert delivered.delivery_status is DeliveryStatus.DELIVERED
    assert delivered.attempts == 0  # no send attempt was spent
    # The poll door reads the answer back off the terminal record.
    assert delivered.caller_view()["answer"] == "the answer"


async def test_an_api_record_forgotten_before_its_callback_answers_gone_and_posts_nothing(monkeypatch, store):
    await create_record(store, _api_record("m-forgotten", "the answer"))

    async def _ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    requests, _ = _wire_callback(monkeypatch, _ok)
    forget_record_before(monkeypatch, "m-forgotten", "bump_attempt")

    assert await delivery_module.deliver("m-forgotten") is False

    assert requests == []
    assert await store.get_record("m-forgotten") is None


@pytest.mark.parametrize("step", ["bump_attempt", "mark_failed"])
async def test_an_api_record_forgotten_before_its_failure_for_a_gone_route_answers_gone(monkeypatch, store, step):
    await create_record(store, _api_record("m-forgotten", "the answer"))
    monkeypatch.setattr(delivery_module, "get_conversations_manager", FakeManager)
    forget_record_before(monkeypatch, "m-forgotten", step)

    assert await delivery_module.deliver("m-forgotten") is False

    assert await store.get_record("m-forgotten") is None


async def test_a_poll_only_api_record_forgotten_before_it_turns_readable_answers_gone(monkeypatch, store, caplog):
    await create_record(store, _no_callback_api_record("m-forgotten", "the answer"))
    monkeypatch.setattr(delivery_module, "get_conversations_manager", lambda: FakeManager(_no_callback_api_route()))
    caplog.clear()
    forget_record_before(monkeypatch, "m-forgotten", "mark_delivered")

    assert await delivery_module.deliver("m-forgotten") is False

    assert await store.get_record("m-forgotten") is None
    assert [record.getMessage() for record in caplog.records if record.levelname == "WARNING"] == [
        "conversations: api record m-forgotten is gone, its thread was forgotten; it is poll-only and its answer was "
        "not turned readable"
    ]


async def test_an_api_record_forgotten_before_its_delivered_write_is_logged_gone_after_its_callback(
    monkeypatch, store, caplog
):
    await create_record(store, _api_record("m-forgotten", "the answer"))

    async def _ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    requests, _ = _wire_callback(monkeypatch, _ok)
    caplog.clear()
    forget_record_before(monkeypatch, "m-forgotten", "mark_delivered")

    assert await delivery_module.deliver("m-forgotten") is True

    assert len(requests) == 1
    assert await store.get_record("m-forgotten") is None
    assert [record.getMessage() for record in caplog.records if record.levelname == "WARNING"] == [
        "conversations: api record m-forgotten is gone, its thread was forgotten; its callback had succeeded"
    ]


@pytest.mark.parametrize("forgotten_in", ["the-post", "the-backoff"])
async def test_an_api_record_forgotten_after_its_callback_was_posted_is_not_posted_again(
    monkeypatch, store, caplog, forgotten_in
):
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_BACKOFF_BASE_SECONDS", "0.01")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_BACKOFF_MAX_SECONDS", "0.01")
    store = ConversationRecordStore(ConversationsSettings())
    await create_record(store, _api_record("m-forgotten", "the answer"))
    record = await stored_record(store, "m-forgotten")
    real_sleep = asyncio.sleep

    async def _forget() -> None:
        assert await store.delete_record(record)

    async def _refuse(request: httpx.Request) -> httpx.Response:
        if forgotten_in == "the-post":
            await _forget()
        return httpx.Response(500)

    async def _backoff(seconds: float) -> None:
        if forgotten_in == "the-backoff":
            await _forget()
        await real_sleep(0)

    requests, _ = _wire_callback(monkeypatch, _refuse)
    monkeypatch.setattr(delivery_api_module.asyncio, "sleep", _backoff)

    assert await delivery_module.deliver("m-forgotten") is True

    assert len(requests) == 1
    assert await store.get_record("m-forgotten") is None
    assert not any("lost the delivery lease" in message for message in caplog.messages)


async def test_the_callback_carries_a_masked_part_as_built(monkeypatch, delivery_redis, store):
    masked = _api_record("m-masked", f"send {PAIR_CODE_MASK}").model_copy(
        update={"answer_parts": [masked_part(AnswerPart(message="send LINK-ABCD1234"))]}
    )
    await create_record(store, masked)

    async def _ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    requests, _ = _wire_callback(monkeypatch, _ok)
    await delivery_api_module._deliver_api(store, await stored_record(store, "m-masked"), "worker-1", store.settings)

    [sent] = requests
    assert json.loads(sent.content) == {
        "message_id": "m-masked",
        "thread_id": "bridge:chat:alice/user-7",
        "status": "answered",
        "answer": "send LINK-ABCD1234",
    }
