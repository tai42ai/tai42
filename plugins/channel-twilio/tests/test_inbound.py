"""The message and status doors — the account and its signature, dedupe, correlation, the answer ladder."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Match, Route
from tai42_contract.channels import AnswerForwardError, InboundAnswerOutcome
from tai42_contract.conversations import (
    DeliveryReceipt,
    InboundMediaKind,
    InboundRejectionReason,
)
from tai42_contract.interactions import (
    MediaSourceReadError,
    MediaStoreUnavailableError,
    MediaTooLargeError,
    MediaTypeNotAllowedError,
)
from tai42_kit.clients.testing import queued_response
from tai42_kit.interactions import MediaIngestOwn
from tai42_kit.net import MediaFetchError, UrlGuardError

import tai42_channel_twilio.inbound
from tai42_channel_twilio.correlation import reserve_pending

from .conftest import (
    DEFAULT_ACCOUNT_SID,
    DEFAULT_AUTH_TOKEN,
    DEFAULT_CONNECTION_ID,
    DEFAULT_NUMBER,
    MOUNT_BASE,
    FakeHttpx,
    FakeRedis,
    StubConnectors,
    build_request,
    compute_signature,
    make_delivery,
    post_route_handler,
    signed_request,
)

pytestmark = pytest.mark.usefixtures("twilio_env")

# The absolute URL Twilio delivers to and signs over (the mount base resolves to
# this at the default). The registered route is the relative ``/inbound`` beneath it.
_PATH = "/api/channels/twilio/inbound"
_TWILIO = "+15550000001"
_SECOND = "+15550000009"
_HUMAN = "+15550000002"
_CALLBACK = "https://app.example/api/interactions/callback/ticket-1"
_SEEN_KEY = "channel:twilio:seen:SM777"


def _pairs(**overrides: str) -> list[tuple[str, str]]:
    form = {"MessageSid": "SM777", "To": _TWILIO, "From": _HUMAN, "Body": "yes please"}
    form.update(overrides)
    return list(form.items())


async def _seed_pending(callback_url: str = _CALLBACK) -> None:
    delivery = make_delivery(callback_url=callback_url)
    await reserve_pending(
        _TWILIO,
        _HUMAN,
        delivery.callback_url,
        delivery.interaction_id,
        delivery.timeout_at,
        on_mismatch=delivery.on_mismatch,
        wording=delivery.wording,
    )


async def _pending_intact(fake_redis: FakeRedis) -> bool:
    return f"channel:twilio:pending:{_TWILIO}:{_HUMAN}" in fake_redis.store


# --- Happy path ---------------------------------------------------------------


async def test_valid_signature_hands_reply_to_shared_ladder(handler, channels, fake_redis: FakeRedis):
    # The signed reply is handed to the ONE shared ladder with the number-pair key,
    # the Body as the answer, and the bridge context; a FORWARDED outcome acks 204
    # and marks the sid seen. The ladder does the forwarding, not the plugin.
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    result = await handler(signed_request(_pairs()))

    assert result.status_code == 204
    assert len(channels.inbound_calls) == 1
    call = channels.inbound_calls[0]
    assert call.channel_id == "twilio"
    assert call.correlation_key == f"{_TWILIO}:{_HUMAN}"
    assert call.answer == "yes please"
    assert call.bridge.channel_id == "twilio"
    assert call.bridge.our_identity == _TWILIO
    assert call.bridge.client_address == _HUMAN
    assert call.bridge.cap_key == _HUMAN
    assert call.bridge.provider_message_id == "SM777"
    # The MessageSid is also the id a later quote of this message names.
    assert call.bridge.medium_message_id == "SM777"
    assert call.bridge.bridge_text == "yes please"
    assert _SEEN_KEY in fake_redis.store  # sid marked seen on a resolved outcome


async def test_answer_is_body_verbatim_minus_outer_whitespace(handler, channels, fake_redis: FakeRedis):
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    await handler(signed_request(_pairs(Body=" yes please \n")))
    # The answer forwarded to the ladder is the Body minus outer whitespace...
    assert channels.inbound_calls[0].answer == "yes please"
    # ...while the bridge text a gone-ask fallback would use is the Body verbatim.
    assert channels.inbound_calls[0].bridge.bridge_text == " yes please \n"


async def test_public_url_reconstructed_from_forwarded_headers(handler, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # The ASGI scope says http://app-internal:8000, the forwarded headers say
    # https://public.example — the signature over the PUBLIC url must validate.
    await _seed_pending()
    fake_httpx.responses.append(queued_response(200))

    result = await handler(signed_request(_pairs(), proto="https", host="public.example"))

    assert result.status_code == 204


async def test_duplicate_form_keys_validate(handler, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A dict-collapsing implementation would drop one MediaUrl0 pair and 401 here.
    await _seed_pending()
    fake_httpx.responses.append(queued_response(200))
    pairs = [*_pairs(), ("MediaUrl0", "https://a.example/1"), ("MediaUrl0", "https://b.example/2")]

    result = await handler(signed_request(pairs))

    assert result.status_code == 204


async def test_query_string_is_part_of_the_signed_url(handler, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    await _seed_pending()
    fake_httpx.responses.append(queued_response(200))

    result = await handler(signed_request(_pairs(), query="x=1"))
    assert result.status_code == 204

    # The same request signed WITHOUT the query must be rejected (a signature failure
    # short-circuits before the store, so no fresh reservation is needed here).
    rejected = await handler(signed_request(_pairs(), query="x=1", sign_url=f"https://public.example{_PATH}"))
    assert rejected.status_code == 401


async def test_fallback_to_request_scheme_and_host_without_proxy_headers(
    handler, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # No X-Forwarded-* headers: the signed URL is the request's own scheme + Host.
    await _seed_pending()
    fake_httpx.responses.append(queued_response(200))

    def strip_forwarded(headers: dict[str, str]) -> None:
        del headers["x-forwarded-proto"]
        del headers["x-forwarded-host"]

    result = await handler(
        signed_request(_pairs(), sign_url=f"http://app-internal:8000{_PATH}", tamper=strip_forwarded)
    )

    assert result.status_code == 204


# --- Fail-closed branches -----------------------------------------------------


async def _assert_rejected(handler, request, fake_redis: FakeRedis, fake_httpx: FakeHttpx, status: int = 401):
    result = await handler(request)
    assert result.status_code == status
    assert not fake_httpx.calls  # zero forwards
    assert await _pending_intact(fake_redis)  # pending NOT consumed


async def test_missing_signature_header_rejected(handler, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    await _seed_pending()
    await _assert_rejected(handler, signed_request(_pairs(), omit_signature=True), fake_redis, fake_httpx)


async def test_wrong_token_signature_rejected(handler, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    await _seed_pending()
    await _assert_rejected(handler, signed_request(_pairs(), token="other-token"), fake_redis, fake_httpx)


async def test_url_mismatch_rejected(handler, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    await _seed_pending()
    request = signed_request(_pairs(), sign_url=f"https://evil.example{_PATH}")
    await _assert_rejected(handler, request, fake_redis, fake_httpx)


async def test_non_base64_signature_rejected(handler, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    await _seed_pending()
    request = signed_request(_pairs(), signature="!!! not base64 !!!")
    await _assert_rejected(handler, request, fake_redis, fake_httpx)


async def test_wrong_digest_length_rejected(handler, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    await _seed_pending()
    request = signed_request(_pairs(), signature="c2hvcnQ=")  # base64("short") — 5 bytes, not 20
    await _assert_rejected(handler, request, fake_redis, fake_httpx)


async def test_each_number_is_verified_with_its_own_token(
    handler, channels, connectors: StubConnectors, fake_redis: FakeRedis
):
    connectors.connect("second", _SECOND, account_sid="ACsecond", auth_token="second-token")
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    first = await handler(signed_request(_pairs()))
    second = await handler(signed_request(_pairs(MessageSid="SM778", To=_SECOND), token="second-token"))

    assert [first.status_code, second.status_code] == [204, 204]
    assert [call.correlation_key for call in channels.inbound_calls] == [f"{_TWILIO}:{_HUMAN}", f"{_SECOND}:{_HUMAN}"]
    # One read of the connection per message.
    assert connectors.reads == [("resolve_by_account", _TWILIO), ("resolve_by_account", _SECOND)]


@pytest.mark.parametrize(("number", "token"), [(_TWILIO, "second-token"), (_SECOND, DEFAULT_AUTH_TOKEN)])
async def test_a_number_is_not_verified_with_another_numbers_token(
    handler, channels, connectors: StubConnectors, fake_redis: FakeRedis, number: str, token: str
):
    connectors.connect("second", _SECOND, account_sid="ACsecond", auth_token="second-token")

    result = await handler(signed_request(_pairs(To=number), token=token))

    assert result.status_code == 401
    assert channels.inbound_calls == []
    assert fake_redis.store == {}


async def test_a_message_to_a_refused_connection_is_401_and_claims_nothing(
    handler, channels, connectors: StubConnectors, fake_redis: FakeRedis, caplog: pytest.LogCaptureFixture
):
    connectors.refuse(DEFAULT_CONNECTION_ID, "The connection is in error.")

    with caplog.at_level("WARNING"):
        result = await handler(signed_request(_pairs()))

    assert result.status_code == 401
    assert channels.inbound_calls == []
    assert fake_redis.store == {}
    assert any("The connection is in error." in record.getMessage() for record in caplog.records)


async def test_a_message_to_a_number_with_no_connection_is_401_and_claims_nothing(
    handler, channels, connectors: StubConnectors, fake_redis: FakeRedis, caplog: pytest.LogCaptureFixture
):
    connectors.remove(DEFAULT_CONNECTION_ID)

    with caplog.at_level("WARNING"):
        result = await handler(signed_request(_pairs()))

    assert result.status_code == 401
    assert channels.inbound_calls == []
    assert fake_redis.store == {}
    assert any("rejected Twilio inbound" in record.getMessage() for record in caplog.records)


async def test_a_message_naming_no_receiving_number_is_401_with_no_connection_read(
    handler, channels, connectors: StubConnectors, fake_redis: FakeRedis
):
    pairs = [pair for pair in _pairs() if pair[0] != "To"]

    result = await handler(signed_request(pairs))

    assert result.status_code == 401
    assert connectors.reads == []
    assert channels.inbound_calls == []
    assert fake_redis.store == {}


async def test_tampered_body_rejected(handler, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    await _seed_pending()
    # Sign one body, deliver another.
    signature = compute_signature("testtoken", f"https://public.example{_PATH}", _pairs())
    request = signed_request(_pairs(Body="no way"), signature=signature)
    await _assert_rejected(handler, request, fake_redis, fake_httpx)


async def test_missing_host_header_rejected(handler, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    await _seed_pending()

    def strip_hosts(headers: dict[str, str]) -> None:
        del headers["x-forwarded-host"]
        del headers["host"]

    await _assert_rejected(handler, signed_request(_pairs(), tamper=strip_hosts), fake_redis, fake_httpx)


async def test_oversized_body_413_before_any_signature_work(handler, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    await _seed_pending()
    # No X-Twilio-Signature header at all, yet the response is 413 (not 401):
    # the bounded read runs BEFORE any HMAC work.
    request = build_request(
        body=b"",
        chunks=[b"x" * (512 * 1024), b"y" * (512 * 1024), b"z"],
        headers={"host": "app-internal:8000", "content-type": "application/x-www-form-urlencoded"},
    )
    await _assert_rejected(handler, request, fake_redis, fake_httpx, status=413)


async def test_non_utf8_body_is_clean_401(
    handler, fake_redis: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    await _seed_pending()
    request = build_request(
        body=b"\xff\xfe",
        headers={
            "host": "app-internal:8000",
            "content-type": "application/x-www-form-urlencoded",
            "x-twilio-signature": "AAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        },
    )

    with caplog.at_level("WARNING"):
        await _assert_rejected(handler, request, fake_redis, fake_httpx)

    assert any("not valid UTF-8" in record.message for record in caplog.records)


# --- Post-signature branches ---------------------------------------------------


async def test_missing_message_sid_is_400(handler, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    await _seed_pending()
    pairs = [pair for pair in _pairs() if pair[0] != "MessageSid"]
    await _assert_rejected(handler, signed_request(pairs), fake_redis, fake_httpx, status=400)


async def test_message_sid_dedupe_skips_second_delivery(handler, channels, fake_redis: FakeRedis):
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    first = await handler(signed_request(_pairs()))
    second = await handler(signed_request(_pairs()))

    assert first.status_code == 204
    assert second.status_code == 204
    # The second delivery is deduped on its MessageSid BEFORE the ladder — the shared
    # handler is consulted exactly once.
    assert len(channels.inbound_calls) == 1


async def test_uncorrelated_unrouted_inbound_logged_ack_no_turn(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    # No pending question and no bound route: accept() raises LookupError -> the
    # bridge logs and success-acks, marks the sid seen, and starts no forward.
    stub_app.conversations.accept_error = LookupError("no channel conversation route matches (twilio, +15550000001)")

    with caplog.at_level("WARNING"):
        result = await handler(signed_request(_pairs()))

    assert result.status_code == 204
    assert not fake_httpx.calls  # no ask forward
    assert len(stub_app.conversations.accept_calls) == 1  # the bridge was attempted
    assert any("unrouted" in record.message for record in caplog.records)
    assert _SEEN_KEY in fake_redis.store  # replay of the same sid dedupes


@pytest.mark.parametrize(
    ("pairs", "kind"),
    [
        # A WhatsApp location shared over Twilio arrives with an empty Body, NumMedia=0 and the
        # Latitude/Longitude/Address/Label parameters.
        (
            {"Body": "", "NumMedia": "0", "Latitude": "37.78", "Longitude": "-122.39", "Label": "Acme"},
            "location",
        ),
        ({"Body": "   "}, "empty"),
    ],
)
async def test_a_blank_inbound_gets_one_unsupported_notice(
    pairs, kind, handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    # No body and no media: the door logs, sends the user one unsupported-type notice,
    # success-acks and marks the sid seen (never a 5xx retry-storm), no turn produced,
    # nothing forwarded.
    with caplog.at_level("WARNING"):
        result = await handler(signed_request(_pairs(**pairs)))

    assert result.status_code == 204
    assert not fake_httpx.calls  # no ask forward
    assert stub_app.conversations.accept_calls == []  # no turn
    assert stub_app.conversations.rejected_calls == [
        {
            "channel_id": "twilio",
            "recipient": _HUMAN,
            "sender_identity": _TWILIO,
            "kind": kind,
            "reason": InboundRejectionReason.UNSUPPORTED_TYPE,
            "locale": None,
        }
    ]
    assert any("blank" in record.message for record in caplog.records)
    assert _SEEN_KEY in fake_redis.store  # replay of the same sid dedupes


async def test_a_redelivered_blank_inbound_sends_no_second_notice(handler, stub_app, fake_redis: FakeRedis):
    await handler(signed_request(_pairs(Body="")))
    await handler(signed_request(_pairs(Body="")))

    assert len(stub_app.conversations.rejected_calls) == 1


def _park(target: Any, name: str, monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold the first call of ``target.name`` until the test resumes it; returns (entered, resume)."""
    entered, resume = asyncio.Event(), asyncio.Event()
    original = getattr(target, name)

    async def parked(*args: Any, **kwargs: Any) -> Any:
        if not entered.is_set():
            entered.set()
            await resume.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(target, name, parked)
    return entered, resume


async def test_a_blank_inbound_redelivered_while_the_first_is_handled_is_refused_503_and_notified_once(
    handler, stub_app, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    entered, resume = _park(stub_app.conversations, "notify_inbound_rejected", monkeypatch)

    first = asyncio.ensure_future(handler(signed_request(_pairs(Body=""))))
    await entered.wait()
    second = await handler(signed_request(_pairs(Body="")))
    resume.set()

    assert second.status_code == 503
    assert (await first).status_code == 204
    assert len(stub_app.conversations.rejected_calls) == 1
    third = await handler(signed_request(_pairs(Body="")))
    assert third.status_code == 204
    assert len(stub_app.conversations.rejected_calls) == 1


async def test_a_reply_redelivered_while_the_first_is_handled_is_refused_503_and_never_reaches_the_ladder_twice(
    handler, channels, stub_app, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # A second pass would find the ask already released by the first and bridge the answer as a new turn.
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    entered, resume = _park(channels, "handle_inbound_answer", monkeypatch)

    first = asyncio.ensure_future(handler(signed_request(_pairs())))
    await entered.wait()
    second = await handler(signed_request(_pairs()))
    resume.set()

    assert second.status_code == 503
    assert (await first).status_code == 204
    assert len(channels.inbound_calls) == 1
    assert stub_app.conversations.accept_calls == []


_LOCATION = {"Body": "", "NumMedia": "0", "Latitude": "37.78", "Longitude": "-122.39"}


@pytest.mark.parametrize("pending", [True, False])
async def test_a_blank_inbound_is_never_an_answer(
    pending, handler, stub_app, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # A blank inbound is content this channel cannot read: it never reaches the answer
    # ladder (where a text question would take "" as its answer), whether or not a question
    # is pending. The user gets one unsupported-type notice, the message is acked and seen,
    # and a pending question stays parked.
    if pending:
        await _seed_pending()
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    result = await handler(signed_request(_pairs(**_LOCATION)))

    assert result.status_code == 204
    assert channels.inbound_calls == []
    assert stub_app.conversations.accept_calls == []
    assert stub_app.conversations.rejected_calls == [
        {
            "channel_id": "twilio",
            "recipient": _HUMAN,
            "sender_identity": _TWILIO,
            "kind": "location",
            "reason": InboundRejectionReason.UNSUPPORTED_TYPE,
            "locale": None,
        }
    ]
    assert not fake_httpx.calls
    assert _SEEN_KEY in fake_redis.store
    assert await _pending_intact(fake_redis) is pending


async def test_the_message_after_a_blank_one_answers_the_pending_question(handler, channels, fake_redis: FakeRedis):
    await _seed_pending()
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    await handler(signed_request(_pairs(**_LOCATION)))
    result = await handler(signed_request(_pairs(MessageSid="SM778", Body="yes")))

    assert result.status_code == 204
    (call,) = channels.inbound_calls
    assert call.answer == "yes"
    assert call.correlation_key == f"{_TWILIO}:{_HUMAN}"


# --- Bridge branch (correlation miss) -----------------------------------------


async def test_uncorrelated_routed_inbound_calls_accept_with_verbatim_args(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # No pending question, a route is bound: accept() is called with To/From/Body
    # verbatim and the MessageSid, the sid is marked seen, and nothing is forwarded.
    result = await handler(signed_request(_pairs(Body="ship it")))

    assert result.status_code == 204
    assert not fake_httpx.calls  # bridge does not use the ask forward
    assert stub_app.conversations.accept_calls == [
        {
            "channel": "twilio",
            "our_identity": _TWILIO,
            "client_address": _HUMAN,
            # The provider attests the From number, so it is also the accountable cap key.
            "cap_key": _HUMAN,
            "text": "ship it",
            "provider_message_id": "SM777",
            "medium_message_id": "SM777",
            "reply_to_medium_message_id": None,
            "params": None,
            "attachments": None,
        }
    ]
    assert _SEEN_KEY in fake_redis.store


# --- Bridge branch: MMS media (correlation miss) ------------------------------

# The vendor MediaUrls Twilio delivers on the webhook (each 307s to a foreign CDN).
_MEDIA0 = "https://media.example/ME0"
_MEDIA1 = "https://media.example/ME1"


async def _aiter_bytes(chunks: tuple[bytes, ...]) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


class _FakeStream:
    """A ``MediaStream``-shaped object the fake ``open_media_stream`` yields."""

    def __init__(
        self,
        *,
        content_type: str | None = None,
        content_length: int | None = None,
        host: str = "cdn.example",
        chunks: tuple[bytes, ...] = (b"media-bytes",),
    ) -> None:
        self.content_type = content_type
        self.content_length = content_length
        self.host = host
        self.chunks = _aiter_bytes(chunks)


def _patch_stream(monkeypatch: pytest.MonkeyPatch, recorder: list[dict[str, Any]], results: list[Any]) -> None:
    """Patch ``open_media_stream`` at the inbound import site with a fake context manager.

    Records each open call's arguments into ``recorder`` and, per call, yields the next
    ``_FakeStream`` in ``results`` or raises it when it is an exception.
    """
    queue = list(results)

    @asynccontextmanager
    async def _open(
        url: str,
        *,
        headers: dict[str, str] | None = None,
        auth: tuple[str, str] | None = None,
        follow_redirects: bool = False,
    ) -> AsyncIterator[Any]:
        recorder.append({"url": url, "headers": headers, "auth": auth, "follow_redirects": follow_redirects})
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        yield item

    monkeypatch.setattr(tai42_channel_twilio.inbound, "open_media_stream", _open)


def _ingested(
    *,
    media_id: str = "A" * 43,
    mime: str = "image/jpeg",
    size: int = 1234,
    sha256: str = "b" * 64,
    filename: str | None = None,
) -> SimpleNamespace:
    """An ``IngestedMedia``-shaped result: the served item plus its metadata."""
    item = SimpleNamespace(filename=filename, url=f"/api/interactions/media/{media_id}")
    return SimpleNamespace(item=item, media_id=media_id, size=size, sha256=sha256, mime=mime, pending=False)


@pytest.fixture
def stub_media(stub_app) -> Any:
    return stub_app.media


def _media_pairs(*, body: str = "", num: int = 1, sid: str = "SM777", **extra: str) -> list[tuple[str, str]]:
    form = {"MessageSid": sid, "To": _TWILIO, "From": _HUMAN, "Body": body, "NumMedia": str(num)}
    form.update(extra)
    return list(form.items())


async def test_media_fetch_passes_basic_auth_and_follows_redirects(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # The vendor fetch carries HTTP Basic auth on the first hop and follows the 307 to the
    # CDN; the kit drops the auth on that cross-origin hop (its own proven behaviour).
    calls: list[dict[str, Any]] = []
    _patch_stream(monkeypatch, calls, [_FakeStream(content_length=1234)])
    stub_media.ingest_results.append(_ingested())

    await handler(signed_request(_media_pairs(MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg")))

    assert calls == [
        {"url": _MEDIA0, "headers": None, "auth": (DEFAULT_ACCOUNT_SID, DEFAULT_AUTH_TOKEN), "follow_redirects": True}
    ]


async def test_media_is_fetched_with_the_receiving_numbers_pair_on_the_messages_one_connection_read(
    handler,
    stub_media,
    connectors: StubConnectors,
    fake_redis: FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
):
    connectors.connect("second", _SECOND, account_sid="ACsecond", auth_token="second-token")
    calls: list[dict[str, Any]] = []
    _patch_stream(monkeypatch, calls, [_FakeStream(), _FakeStream()])
    stub_media.ingest_results.extend([_ingested(), _ingested()])
    pairs = _media_pairs(
        num=2,
        To=_SECOND,
        MediaUrl0=_MEDIA0,
        MediaContentType0="image/jpeg",
        MediaUrl1=_MEDIA1,
        MediaContentType1="image/jpeg",
    )

    result = await handler(signed_request(pairs, token="second-token"))

    assert result.status_code == 204
    assert [call["auth"] for call in calls] == [("ACsecond", "second-token")] * 2
    assert connectors.reads == [("resolve_by_account", _SECOND)]


@pytest.mark.parametrize("settings", [{}, {"media": {"max_image_bytes": 5}}])
async def test_mms_media_is_ingested_under_what_its_connection_sets_for_itself(
    handler, stub_app, stub_media, connectors, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch, settings
):
    connectors.connect(DEFAULT_CONNECTION_ID, DEFAULT_NUMBER, settings=settings)
    stub_media.ingest_results.append(_ingested())
    _patch_stream(monkeypatch, [], [_FakeStream(content_type="image/jpeg", content_length=2048)])

    await handler(signed_request(_media_pairs(MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg")))

    (ingest,) = stub_media.ingest_calls
    assert ingest["own"] == MediaIngestOwn.model_validate(settings.get("media", {}))


async def test_mms_single_image_fetches_ingests_and_bridges_served_turn(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # An MMS image is fetched, streamed to the ONE ingest chokepoint, and bridged as a served
    # turn: the Body rides as text, the typed attachment AND the parity media_* params (with the
    # SERVED id) come off one ingest, the provider id is sid-0.
    served = _ingested(media_id="C" * 43, mime="image/jpeg", size=2048)
    stub_media.ingest_results.append(served)
    _patch_stream(monkeypatch, [], [_FakeStream(content_type="image/jpeg", content_length=2048)])

    result = await handler(
        signed_request(_media_pairs(body="look at this", MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg"))
    )

    assert result.status_code == 204
    (ingest,) = stub_media.ingest_calls
    assert ingest["kind_hint"] is InboundMediaKind.IMAGE
    assert ingest["declared_mime"] == "image/jpeg"
    assert ingest["filename"] is None
    assert ingest["declared_size"] == 2048
    assert ingest["origin"].channel_id == "twilio"
    assert ingest["origin"].participant_identity == _HUMAN
    assert ingest["origin"].message_id == "SM777-0"
    (accept,) = stub_app.conversations.accept_calls
    assert accept["text"] == "look at this"
    assert accept["provider_message_id"] == "SM777-0"
    assert accept["attachments"] == [served.item]
    assert accept["params"] == {
        "media_kind": "image",
        "media_id": served.media_id,
        "media_mime_type": served.mime,
        "media_sha256": served.sha256,
        "media_size": str(served.size),
    }
    assert _SEEN_KEY in fake_redis.store


async def test_mms_multiple_media_bridges_one_served_turn_per_item(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # NumMedia=2, blank Body: each item is fetched and ingested independently into one served
    # turn under a distinct provider id sid-N; a caption-less item uses the [kind] placeholder.
    served0 = _ingested(media_id="D" * 43, mime="image/png", size=10)
    served1 = _ingested(media_id="E" * 43, mime="video/mp4", size=20)
    stub_media.ingest_results.extend([served0, served1])
    calls: list[dict[str, Any]] = []
    _patch_stream(
        monkeypatch,
        calls,
        [_FakeStream(content_length=10), _FakeStream(content_length=20)],
    )

    result = await handler(
        signed_request(
            _media_pairs(
                num=2,
                MediaUrl0=_MEDIA0,
                MediaContentType0="image/png",
                MediaUrl1=_MEDIA1,
                MediaContentType1="video/mp4",
            )
        )
    )

    assert result.status_code == 204
    assert [call["url"] for call in calls] == [_MEDIA0, _MEDIA1]
    accepts = stub_app.conversations.accept_calls
    assert [call["provider_message_id"] for call in accepts] == ["SM777-0", "SM777-1"]
    # Both records come from the one message, so both carry its MessageSid as the quotable id.
    assert [call["medium_message_id"] for call in accepts] == ["SM777", "SM777"]
    assert accepts[0]["text"] == "[image]"
    assert accepts[0]["attachments"] == [served0.item]
    assert accepts[0]["params"]["media_id"] == served0.media_id
    assert accepts[1]["text"] == "[video]"
    assert accepts[1]["attachments"] == [served1.item]
    assert accepts[1]["params"]["media_kind"] == "video"
    assert _SEEN_KEY in fake_redis.store


@pytest.mark.parametrize(("body", "turn_text"), [("", "[image]"), ("look at this", "look at this")])
async def test_a_media_message_is_never_an_answer_to_a_pending_question(
    body, turn_text, handler, stub_app, stub_media, channels, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # A message that carries media bridges as a turn per media item, with or without a caption:
    # it never reaches the answer ladder (where a text question would take its Body as the answer
    # and the media would be lost), and the pending question stays parked.
    await _seed_pending()
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    served = _ingested()
    stub_media.ingest_results.append(served)
    _patch_stream(monkeypatch, [], [_FakeStream()])

    result = await handler(signed_request(_media_pairs(body=body, MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg")))

    assert result.status_code == 204
    assert channels.inbound_calls == []
    (accept,) = stub_app.conversations.accept_calls
    assert accept["text"] == turn_text
    assert accept["provider_message_id"] == "SM777-0"
    assert accept["attachments"] == [served.item]
    assert stub_app.conversations.rejected_calls == []
    assert _SEEN_KEY in fake_redis.store
    assert await _pending_intact(fake_redis) is True


async def test_mms_blank_body_document_bridges_with_sanitised_placeholder(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # A blank Body + a document bridges: the [document: <name>] placeholder keeps the turn
    # non-blank, carrying the seam-derived SANITISED filename (never a raw vendor name).
    served = _ingested(media_id="F" * 43, mime="application/pdf", size=99, filename="document.pdf")
    stub_media.ingest_results.append(served)
    _patch_stream(monkeypatch, [], [_FakeStream(content_length=99)])

    result = await handler(
        signed_request(_media_pairs(body="   ", MediaUrl0=_MEDIA0, MediaContentType0="application/pdf"))
    )

    assert result.status_code == 204
    (accept,) = stub_app.conversations.accept_calls
    assert accept["text"] == "[document: document.pdf]"
    assert accept["provider_message_id"] == "SM777-0"
    assert accept["params"]["media_filename"] == "document.pdf"
    assert _SEEN_KEY in fake_redis.store


async def test_twilio_parity_media_filename_equals_sanitised(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # Twilio sends NO vendor filename (ingest is called with filename=None); the bridged parity
    # media_filename equals the SANITISED ingested.item.filename the seam derives for a document.
    served = _ingested(media_id="G" * 43, mime="application/pdf", size=99, filename="document.pdf")
    stub_media.ingest_results.append(served)
    _patch_stream(monkeypatch, [], [_FakeStream(content_length=99)])

    await handler(signed_request(_media_pairs(body="report", MediaUrl0=_MEDIA0, MediaContentType0="application/pdf")))

    assert stub_media.ingest_calls[0]["filename"] is None
    (accept,) = stub_app.conversations.accept_calls
    assert accept["params"]["media_filename"] == served.item.filename == "document.pdf"


async def test_twilio_placeholder_label_uses_sanitised_filename(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # A blank-Body document → the placeholder carries the sanitised name; an image → the seam
    # gives no filename, so media_filename is absent from the params.
    served_doc = _ingested(media_id="H" * 43, mime="application/pdf", size=99, filename="document.pdf")
    served_img = _ingested(media_id="I" * 43, mime="image/png", size=42, filename=None)
    stub_media.ingest_results.extend([served_doc, served_img])
    _patch_stream(monkeypatch, [], [_FakeStream(content_length=99), _FakeStream(content_length=42)])

    await handler(signed_request(_media_pairs(body="   ", MediaUrl0=_MEDIA0, MediaContentType0="application/pdf")))
    doc_accept = stub_app.conversations.accept_calls[0]
    assert doc_accept["text"] == "[document: document.pdf]"
    assert doc_accept["params"]["media_filename"] == "document.pdf"

    await handler(
        signed_request(_media_pairs(body="   ", sid="SM888", MediaUrl0=_MEDIA1, MediaContentType0="image/png"))
    )
    img_accept = stub_app.conversations.accept_calls[1]
    assert img_accept["text"] == "[image]"
    assert "media_filename" not in img_accept["params"]


# --- Bridge branch: MMS media failures ----------------------------------------


async def test_over_cap_media_blank_body_notifies_too_large_and_acks(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # A blank-Body over-cap media: the chokepoint raises MediaTooLargeError -> notify TOO_LARGE
    # and ack; no turn is bridged (no caption), the sid is marked seen (permanent, no redeliver).
    stub_media.ingest_results.append(MediaTooLargeError("media exceeds the image cap"))
    _patch_stream(monkeypatch, [], [_FakeStream(content_length=10_000_000)])

    result = await handler(signed_request(_media_pairs(MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg")))

    assert result.status_code == 204
    assert stub_app.conversations.rejected_calls == [
        {
            "channel_id": "twilio",
            "recipient": _HUMAN,
            "sender_identity": _TWILIO,
            "kind": "image",
            "reason": InboundRejectionReason.TOO_LARGE,
            "locale": None,
        }
    ]
    assert stub_app.conversations.accept_calls == []  # no caption -> no turn, never a silent drop
    assert _SEEN_KEY in fake_redis.store


async def test_permanent_reject_with_caption_bridges_caption_text_turn(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # A first item over-cap WITH a Body caption: notify TOO_LARGE AND bridge the caption as a
    # text turn carrying only the kind/mime parity params (no served reference — the media is gone).
    stub_media.ingest_results.append(MediaTooLargeError("too big"))
    _patch_stream(monkeypatch, [], [_FakeStream(content_length=10_000_000)])

    result = await handler(
        signed_request(_media_pairs(body="look at this", MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg"))
    )

    assert result.status_code == 204
    assert stub_app.conversations.rejected_calls[0]["reason"] is InboundRejectionReason.TOO_LARGE
    (accept,) = stub_app.conversations.accept_calls
    assert accept["text"] == "look at this"
    assert accept["provider_message_id"] == "SM777-0"
    assert accept["medium_message_id"] == "SM777"
    assert accept["attachments"] is None
    assert accept["params"] == {"media_kind": "image", "media_mime_type": "image/jpeg"}
    assert _SEEN_KEY in fake_redis.store


async def test_media_gone_notifies_could_not_receive_and_acks(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # A 404 at open (the media is gone) is a permanent, non-transient MediaFetchError -> notify
    # COULD_NOT_RECEIVE and ack; the ingest chokepoint is never reached.
    _patch_stream(monkeypatch, [], [MediaFetchError(host="cdn.example", status_code=404)])

    result = await handler(signed_request(_media_pairs(MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg")))

    assert result.status_code == 204
    assert stub_app.conversations.rejected_calls[0]["reason"] is InboundRejectionReason.COULD_NOT_RECEIVE
    assert stub_media.ingest_calls == []
    assert stub_app.conversations.accept_calls == []
    assert _SEEN_KEY in fake_redis.store


async def test_disallowed_type_notifies_unsupported_and_acks(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    stub_media.ingest_results.append(MediaTypeNotAllowedError("sniffed type not on the allowlist"))
    _patch_stream(monkeypatch, [], [_FakeStream(content_length=42)])

    result = await handler(signed_request(_media_pairs(MediaUrl0=_MEDIA0, MediaContentType0="image/svg+xml")))

    assert result.status_code == 204
    assert stub_app.conversations.rejected_calls[0]["reason"] is InboundRejectionReason.UNSUPPORTED_TYPE
    assert _SEEN_KEY in fake_redis.store


async def test_store_unavailable_notifies_could_not_receive_and_acks(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    stub_media.ingest_results.append(MediaStoreUnavailableError("no blob provider registered"))
    _patch_stream(monkeypatch, [], [_FakeStream(content_length=42)])

    result = await handler(signed_request(_media_pairs(MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg")))

    assert result.status_code == 204
    assert stub_app.conversations.rejected_calls[0]["reason"] is InboundRejectionReason.COULD_NOT_RECEIVE
    assert _SEEN_KEY in fake_redis.store


async def test_url_guard_error_notifies_could_not_receive_and_acks(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    _patch_stream(monkeypatch, [], [UrlGuardError("target host is not public")])

    result = await handler(signed_request(_media_pairs(MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg")))

    assert result.status_code == 204
    assert stub_app.conversations.rejected_calls[0]["reason"] is InboundRejectionReason.COULD_NOT_RECEIVE
    assert _SEEN_KEY in fake_redis.store


async def test_transient_fetch_5xx_raises_and_does_not_dedupe(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # A 5xx at open is a transient MediaFetchError -> propagate (5xx webhook) so Twilio
    # redelivers; the sid is NOT marked seen and nothing is notified.
    _patch_stream(monkeypatch, [], [MediaFetchError(host="cdn.example", status_code=502)])

    with pytest.raises(MediaFetchError):
        await handler(signed_request(_media_pairs(MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg")))

    assert _SEEN_KEY not in fake_redis.store
    assert stub_app.conversations.rejected_calls == []
    assert stub_app.conversations.accept_calls == []


async def test_source_read_error_raises_and_does_not_dedupe(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # A body-read fault surfaced by the seam is transient -> propagate, sid unmarked.
    stub_media.ingest_results.append(MediaSourceReadError("torn read from the vendor stream"))
    _patch_stream(monkeypatch, [], [_FakeStream(content_length=42)])

    with pytest.raises(MediaSourceReadError):
        await handler(signed_request(_media_pairs(MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg")))

    assert _SEEN_KEY not in fake_redis.store
    assert stub_app.conversations.rejected_calls == []


async def test_transient_raise_then_redelivery_reprocesses(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # First delivery: a transient fetch fault raises (sid unmarked). Twilio redelivers the same
    # MessageSid: dedupe does NOT short-circuit (unmarked), and the retry ingests and bridges.
    served = _ingested(media_id="J" * 43)
    stub_media.ingest_results.append(served)
    _patch_stream(
        monkeypatch,
        [],
        [MediaFetchError(host="cdn.example", status_code=503), _FakeStream(content_length=5)],
    )

    with pytest.raises(MediaFetchError):
        await handler(signed_request(_media_pairs(MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg")))
    assert _SEEN_KEY not in fake_redis.store

    result = await handler(signed_request(_media_pairs(MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg")))

    assert result.status_code == 204
    assert len(stub_app.conversations.accept_calls) == 1
    assert _SEEN_KEY in fake_redis.store


async def test_permanent_reject_notice_not_repeated_when_a_sibling_item_faults_transiently(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # NumMedia=2, blank Body: item 0 is permanently over-cap, item 1 faults transiently on the
    # first pass (the door raises, the sid stays unmarked). Twilio redelivers the same sid: item
    # 0's rejection — already delivered, marked under its own per-item seen key — is NOT sent
    # again, and item 1 now bridges cleanly. Exactly ONE notice across both passes, item 1 once.
    served = _ingested(media_id="L" * 43, mime="image/png", size=5)
    stub_media.ingest_results.extend(
        [MediaTooLargeError("over the image cap"), MediaTooLargeError("over the image cap"), served]
    )
    _patch_stream(
        monkeypatch,
        [],
        [
            _FakeStream(content_length=10_000_000),
            MediaFetchError(host="cdn.example", status_code=503),
            _FakeStream(content_length=10_000_000),
            _FakeStream(content_length=5),
        ],
    )
    pairs = _media_pairs(
        num=2,
        MediaUrl0=_MEDIA0,
        MediaContentType0="image/jpeg",
        MediaUrl1=_MEDIA1,
        MediaContentType1="image/png",
    )

    with pytest.raises(MediaFetchError):
        await handler(signed_request(pairs))
    assert _SEEN_KEY not in fake_redis.store  # sid unmarked -> Twilio redelivers
    assert len(stub_app.conversations.rejected_calls) == 1  # item 0 rejected once on the first pass
    assert stub_app.conversations.rejected_calls[0]["reason"] is InboundRejectionReason.TOO_LARGE

    result = await handler(signed_request(pairs))

    assert result.status_code == 204
    assert len(stub_app.conversations.rejected_calls) == 1  # NOT repeated on the redelivery
    (accept,) = stub_app.conversations.accept_calls
    assert accept["provider_message_id"] == "SM777-1"  # item 1 bridged once
    assert accept["attachments"] == [served.item]
    assert _SEEN_KEY in fake_redis.store


async def test_mms_redelivery_deduped_no_second_fetch(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # A successful MMS marks the sid seen; a redelivery of the same MessageSid short-circuits on
    # dedupe before any fetch/ingest/accept.
    stub_media.ingest_results.append(_ingested(media_id="K" * 43))
    _patch_stream(monkeypatch, [], [_FakeStream(content_length=5)])

    first = await handler(signed_request(_media_pairs(MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg")))
    second = await handler(signed_request(_media_pairs(MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg")))

    assert first.status_code == 204
    assert second.status_code == 204
    assert len(stub_media.ingest_calls) == 1
    assert len(stub_app.conversations.accept_calls) == 1


async def test_no_body_no_media_is_acked_with_one_notice(
    handler, stub_app, fake_redis: FakeRedis, caplog: pytest.LogCaptureFixture
):
    # NumMedia=0 and an empty Body: the door logs, sends one notice and success-acks (no turn,
    # no retry).
    with caplog.at_level("WARNING"):
        result = await handler(signed_request(_media_pairs(body="", num=0)))

    assert result.status_code == 204
    assert stub_app.conversations.accept_calls == []
    (rejected,) = stub_app.conversations.rejected_calls
    assert rejected["kind"] == "empty"
    assert rejected["reason"] is InboundRejectionReason.UNSUPPORTED_TYPE
    assert any("blank" in record.message for record in caplog.records)
    assert _SEEN_KEY in fake_redis.store


async def test_sms_text_only_num_media_zero_bridges_single_text_turn(handler, stub_app, fake_redis: FakeRedis):
    # NumMedia=0 is the unchanged text path: one turn under the bare sid, the Body verbatim,
    # no media_* params.
    pairs = [
        ("MessageSid", "SM777"),
        ("To", _TWILIO),
        ("From", _HUMAN),
        ("Body", "ship it"),
        ("NumMedia", "0"),
    ]

    result = await handler(signed_request(pairs))

    assert result.status_code == 204
    assert stub_app.conversations.accept_calls == [
        {
            "channel": "twilio",
            "our_identity": _TWILIO,
            "client_address": _HUMAN,
            "cap_key": _HUMAN,
            "text": "ship it",
            "provider_message_id": "SM777",
            "medium_message_id": "SM777",
            "reply_to_medium_message_id": None,
            "params": None,
            "attachments": None,
        }
    ]
    assert _SEEN_KEY in fake_redis.store


async def test_non_integer_num_media_propagates_and_makes_no_turn(handler, stub_app, fake_redis: FakeRedis):
    # A present-but-non-integer NumMedia is a Twilio protocol violation: _media_count raises
    # ValueError, which the door propagates (surfaced as a 5xx) rather than treating the
    # delivery as media-less; no turn is accepted and the sid is not marked seen.
    pairs = [
        ("MessageSid", "SM777"),
        ("To", _TWILIO),
        ("From", _HUMAN),
        ("Body", "ship it"),
        ("NumMedia", "x"),
    ]

    with pytest.raises(ValueError, match="invalid literal for int"):
        await handler(signed_request(pairs))

    assert stub_app.conversations.accept_calls == []
    assert _SEEN_KEY not in fake_redis.store


async def test_pending_question_resolves_before_bridge(handler, stub_app, channels, fake_redis: FakeRedis):
    # a correlated pending question resolves the ask via the ladder and never reaches
    # the caller's fresh-turn bridge.
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    result = await handler(signed_request(_pairs()))

    assert result.status_code == 204
    assert len(channels.inbound_calls) == 1
    assert stub_app.conversations.accept_calls == []  # the caller's bridge was NOT reached


async def test_signature_failure_short_circuits_before_bridge(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # Regression: a bad signature is rejected before any correlation or bridge code.
    result = await handler(signed_request(_pairs(), token="other-token"))

    assert result.status_code == 401
    assert stub_app.conversations.accept_calls == []
    assert _SEEN_KEY not in fake_redis.store


async def test_dedupe_hit_short_circuits_before_bridge(handler, stub_app, channels, fake_redis: FakeRedis):
    # Regression: an already-seen MessageSid short-circuits before the ladder and bridge.
    fake_redis.store[_SEEN_KEY] = "done"

    result = await handler(signed_request(_pairs()))

    assert result.status_code == 204
    assert channels.inbound_calls == []  # the ladder was never consulted
    assert stub_app.conversations.accept_calls == []


async def test_bridge_overflow_propagates_and_does_not_dedupe(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # A retryable/infrastructure failure from accept() (not a LookupError) propagates
    # as a 5xx so Twilio redelivers; the sid is NOT marked seen.
    stub_app.conversations.accept_error = RuntimeError("per-thread FIFO is full")

    with pytest.raises(RuntimeError, match="FIFO is full"):
        await handler(signed_request(_pairs()))

    assert _SEEN_KEY not in fake_redis.store


async def test_ladder_forward_error_raises_and_does_not_dedupe(handler, channels, fake_redis: FakeRedis):
    # A question's submit check that failed surfaces as AnswerForwardError from the ladder
    # (which keeps the correlation for the retry); the plugin lets it propagate and does
    # NOT mark the sid seen, so Twilio's redelivery re-runs the ladder.
    channels.inbound_error = AnswerForwardError("the question's submit check failed: oops")

    with pytest.raises(AnswerForwardError, match="submit check failed"):
        await handler(signed_request(_pairs()))

    assert _SEEN_KEY not in fake_redis.store  # NOT marked seen — the retry must not dedupe away


async def test_ladder_bridged_outcome_acks_and_marks_seen(handler, channels, fake_redis: FakeRedis):
    # A BRIDGED outcome (the ask is gone / a hard mismatch — the ladder already bridged
    # the reply internally, carrying the Body verbatim under the MessageSid dedupe key)
    # acks 204 and marks the sid seen so a redelivery is not re-processed.
    channels.inbound_outcome = InboundAnswerOutcome.BRIDGED

    result = await handler(signed_request(_pairs(Body="ship it")))

    assert result.status_code == 204
    assert len(channels.inbound_calls) == 1
    assert channels.inbound_calls[0].bridge.bridge_text == "ship it"
    assert channels.inbound_calls[0].bridge.provider_message_id == "SM777"
    assert _SEEN_KEY in fake_redis.store

    # Twilio redelivers the same MessageSid: dedupe short-circuits — the ladder is not
    # consulted a second time.
    redelivery = await handler(signed_request(_pairs(Body="ship it")))
    assert redelivery.status_code == 204
    assert len(channels.inbound_calls) == 1  # still once


async def test_ladder_retry_kept_outcome_acks_and_marks_seen(handler, channels, fake_redis: FakeRedis):
    # A RETRY_KEPT outcome (the door rejected a re-answerable ask; the ladder kept the
    # correlation and told the participant what's expected) acks 204 and marks the sid seen —
    # redelivering the same body would be rejected again.
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT

    result = await handler(signed_request(_pairs()))

    assert result.status_code == 204
    assert len(channels.inbound_calls) == 1
    assert _SEEN_KEY in fake_redis.store


# --- Signed delivery-status route ---------------------------------------------

_STATUS_ROUTE = "/status/{identity}"


def _status_path(number: str) -> str:
    return f"{MOUNT_BASE}/status/{quote(number, safe='')}"


_STATUS_PATH = _status_path(_TWILIO)


@pytest.fixture
def status_handler(stub_app) -> Callable[..., Awaitable[Response]]:
    """The status door, its path parameters read from the request's path as the router reads them."""
    handler = post_route_handler(stub_app, _STATUS_ROUTE)
    route = Route(MOUNT_BASE + _STATUS_ROUTE, handler, methods=["POST"])

    async def call(request: Request) -> Response:
        match, child_scope = route.matches(request.scope)
        assert match is Match.FULL
        request.scope.update(child_scope)
        return await handler(request)

    return call


def _status_pairs(status: str, sid: str = "SM777") -> list[tuple[str, str]]:
    return [("MessageSid", sid), ("MessageStatus", status)]


@pytest.mark.parametrize("number", ["whatsapp:+15550000009", _SECOND])
async def test_a_status_signed_over_the_encoded_path_records_its_receipt(
    status_handler, stub_app, connectors: StubConnectors, number: str
):
    # Twilio signs the address the send named, its number percent-encoded, and the body names no number.
    connectors.connect("second", number, account_sid="ACsecond", auth_token="second-token")
    path = _status_path(number)
    assert "%2B" in path

    result = await status_handler(signed_request(_status_pairs("delivered"), path=path, token="second-token"))

    assert result.status_code == 204
    assert connectors.reads == [("resolve_by_account", number)]
    assert stub_app.conversations.status_calls == [
        {"channel": "twilio", "provider_message_id": "SM777", "status": DeliveryReceipt.DELIVERED, "errors": None}
    ]


async def test_a_status_is_verified_with_the_token_of_the_number_in_its_path(
    status_handler, stub_app, connectors: StubConnectors
):
    connectors.connect("second", _SECOND, account_sid="ACsecond", auth_token="second-token")
    pairs = [*_status_pairs("failed"), ("From", _TWILIO)]

    result = await status_handler(signed_request(pairs, path=_status_path(_SECOND), token=DEFAULT_AUTH_TOKEN))

    assert result.status_code == 401
    assert connectors.reads == [("resolve_by_account", _SECOND)]
    assert stub_app.conversations.status_calls == []


async def test_a_status_for_a_refused_connection_is_401_and_records_nothing(
    status_handler, stub_app, connectors: StubConnectors
):
    connectors.refuse(DEFAULT_CONNECTION_ID, "The connection is in error.")

    result = await status_handler(signed_request(_status_pairs("delivered"), path=_STATUS_PATH))

    assert result.status_code == 401
    assert stub_app.conversations.status_calls == []


async def test_a_status_for_a_number_with_no_connection_is_401_and_records_nothing(
    status_handler, stub_app, connectors: StubConnectors
):
    connectors.remove(DEFAULT_CONNECTION_ID)

    result = await status_handler(signed_request(_status_pairs("delivered"), path=_STATUS_PATH))

    assert result.status_code == 401
    assert stub_app.conversations.status_calls == []


@pytest.mark.parametrize("status", ["failed", "undelivered"])
async def test_status_failed_records_failed(status_handler, stub_app, status: str):
    pairs = [*_status_pairs(status), ("ErrorCode", "30003")]
    result = await status_handler(signed_request(pairs, path=_STATUS_PATH))

    assert result.status_code == 204
    assert stub_app.conversations.status_calls == [
        {"channel": "twilio", "provider_message_id": "SM777", "status": DeliveryReceipt.FAILED, "errors": "30003"}
    ]


@pytest.mark.parametrize("status", ["delivered", "read"])
async def test_status_delivered_or_read_records_delivered(status_handler, stub_app, status: str):
    # ``read``: the recipient opened the message, so it was delivered.
    result = await status_handler(signed_request(_status_pairs(status), path=_STATUS_PATH))

    assert result.status_code == 204
    assert stub_app.conversations.status_calls == [
        {"channel": "twilio", "provider_message_id": "SM777", "status": DeliveryReceipt.DELIVERED, "errors": None}
    ]


@pytest.mark.parametrize("status", ["queued", "sent", "sending"])
async def test_status_intermediate_is_benign_noop(status_handler, stub_app, status: str):
    result = await status_handler(signed_request(_status_pairs(status), path=_STATUS_PATH))

    assert result.status_code == 204
    assert stub_app.conversations.status_calls == []  # nothing recorded for a non-terminal status


async def test_status_unknown_sid_is_benign_204(status_handler, stub_app, caplog: pytest.LogCaptureFixture):
    # record_delivery_status raises LookupError for a sid the bridge does not track;
    # the route acks rather than 5xx-ing the provider for a message we do not own.
    stub_app.conversations.status_error = LookupError("outbound id SM777 maps to no answer record")

    with caplog.at_level("INFO"):
        result = await status_handler(signed_request(_status_pairs("failed"), path=_STATUS_PATH))

    assert result.status_code == 204
    assert any("untracked message SM777" in record.message for record in caplog.records)


async def test_status_send_hit_posts_receipt_no_untracked_log(
    status_handler, stub_app, caplog: pytest.LogCaptureFixture
):
    # The bridge does not own the sid (LookupError), but it is a notify_user send: the
    # send-receipt seam resolves it and posts the receipt onto the trace, so NO untracked log.
    stub_app.conversations.status_error = LookupError("outbound id SM777 maps to no answer record")
    stub_app.channels.send_receipt_result = True

    with caplog.at_level("INFO"):
        result = await status_handler(signed_request(_status_pairs("delivered"), path=_STATUS_PATH))

    assert result.status_code == 204
    (call,) = stub_app.channels.send_receipt_calls
    assert call["channel"] == "twilio"
    assert call["provider_message_id"] == "SM777"
    assert call["status"] is DeliveryReceipt.DELIVERED
    assert not any("untracked message SM777" in record.message for record in caplog.records)


async def test_receipt_while_pending_delivery_is_acked_not_5xx(status_handler, stub_app):
    # A status callback whose record is still pending_delivery (the send loop published the
    # outbound reverse index but has not reached mark_provisional): the seam RECORDS the receipt
    # and returns without raising, so the door acks 204 — never a 5xx that would have Twilio
    # redeliver. The receipt is asserted through the record: its receipts hold it under the
    # message's id while it stays pending_delivery.
    stub_app.conversations.records["SM777"] = SimpleNamespace(delivery_status="pending_delivery", receipts={})

    result = await status_handler(signed_request(_status_pairs("delivered"), path=_STATUS_PATH))

    assert result.status_code == 204
    record = stub_app.conversations.records["SM777"]
    assert record.delivery_status == "pending_delivery"
    assert record.receipts == {"SM777": "delivered"}


async def test_receipt_after_provisional_applies_terminal(status_handler, stub_app):
    # The same door with a record that already reached provisional: the seam applies the
    # terminal in place (the existing handling) and the door still acks 204.
    stub_app.conversations.records["SM777"] = SimpleNamespace(delivery_status="provisional", receipts={})

    result = await status_handler(signed_request(_status_pairs("delivered"), path=_STATUS_PATH))

    assert result.status_code == 204
    record = stub_app.conversations.records["SM777"]
    assert record.delivery_status == "delivered"
    assert record.receipts == {"SM777": "delivered"}


async def test_receipt_conflicting_terminal_is_acked(status_handler, stub_app):
    # A receipt that conflicts with an already-terminal record is a benign no-op the seam logs
    # and returns from; the door still acks 204 and the record is left as it stands.
    stub_app.conversations.records["SM777"] = SimpleNamespace(delivery_status="delivered", receipts={})

    result = await status_handler(signed_request(_status_pairs("failed"), path=_STATUS_PATH))

    assert result.status_code == 204
    assert stub_app.conversations.records["SM777"].delivery_status == "delivered"


async def test_status_bad_signature_is_401(status_handler, stub_app):
    result = await status_handler(signed_request(_status_pairs("failed"), path=_STATUS_PATH, token="other-token"))

    assert result.status_code == 401
    assert stub_app.conversations.status_calls == []


async def test_status_missing_sid_is_400(status_handler, stub_app):
    result = await status_handler(signed_request([("MessageStatus", "delivered")], path=_STATUS_PATH))

    assert result.status_code == 400
    assert stub_app.conversations.status_calls == []


async def test_status_missing_status_is_400(status_handler, stub_app):
    result = await status_handler(signed_request([("MessageSid", "SM777")], path=_STATUS_PATH))

    assert result.status_code == 400
    assert stub_app.conversations.status_calls == []


async def test_an_over_bound_params_set_bridges_without_params_and_is_counted(
    stub_app, fake_redis: FakeRedis, monkeypatch, caplog
):
    # Twilio redelivers a 5xx: an over-bound set is DROPPED (one WARNING naming the door, one
    # count) and the participant's caption still bridges, without params.
    from prometheus_client import REGISTRY

    from tai42_channel_twilio import inbound as inbound_module

    def _dropped() -> float:
        return (
            REGISTRY.get_sample_value("tai_entry_params_dropped_total", {"door": "channel:twilio", "unit": "set"})
            or 0.0
        )

    monkeypatch.setattr(inbound_module, "build_inbound_media_params", lambda **_: {f"k{i}": "v" for i in range(17)})
    before = _dropped()
    with caplog.at_level("WARNING"):
        await inbound_module._reject_media_item(
            our_identity=_TWILIO,
            client_address=_HUMAN,
            kind=InboundMediaKind.IMAGE,
            reason=InboundRejectionReason.TOO_LARGE,
            caption="see this",
            declared_mime="image/png",
            message_sid="SM-over-bound",
            index=0,
            reply_to_medium_message_id=None,
        )

    (accept,) = stub_app.conversations.accept_calls
    assert accept["text"] == "see this"
    assert accept["params"] is None
    assert _dropped() == before + 1
    assert [r for r in caplog.records if "channel:twilio entry params dropped" in r.getMessage()]


# --- the quoted message's id ----------------------------------------------------------------------

_WA_TWILIO = f"whatsapp:{_TWILIO}"
_WA_HUMAN = f"whatsapp:{_HUMAN}"
_QUOTED = "SMquoted0001"


def _wa_pairs(**overrides: str) -> list[tuple[str, str]]:
    """A WhatsApp-over-Twilio reply to ``_QUOTED``: Twilio sends ``OriginalRepliedMessageSid`` for it."""
    return _pairs(To=_WA_TWILIO, From=_WA_HUMAN, OriginalRepliedMessageSid=_QUOTED, **overrides)


@pytest.fixture
def whatsapp_sender(connectors: StubConnectors) -> None:
    connectors.connect("whatsapp", _WA_TWILIO)


@pytest.mark.usefixtures("whatsapp_sender")
@pytest.mark.parametrize("outcome", [InboundAnswerOutcome.FORWARDED, InboundAnswerOutcome.BRIDGED])
async def test_a_whatsapp_reply_answering_an_ask_hands_the_ladder_bridge_the_quoted_sid(
    handler, channels, fake_redis: FakeRedis, outcome
):
    channels.inbound_outcome = outcome

    result = await handler(signed_request(_wa_pairs()))

    assert result.status_code == 204
    (call,) = channels.inbound_calls
    assert call.bridge.medium_message_id == "SM777"
    assert call.bridge.reply_to_medium_message_id == _QUOTED


@pytest.mark.usefixtures("whatsapp_sender")
async def test_a_whatsapp_reply_with_no_pending_ask_hands_accept_the_quoted_sid(
    handler, stub_app, fake_redis: FakeRedis
):
    result = await handler(signed_request(_wa_pairs()))

    assert result.status_code == 204
    (accept,) = stub_app.conversations.accept_calls
    assert accept["text"] == "yes please"
    assert accept["reply_to_medium_message_id"] == _QUOTED


@pytest.mark.parametrize(
    "pairs", [_pairs(), _pairs(OriginalRepliedMessageSid=""), _pairs(OriginalRepliedMessageSid=" ")]
)
async def test_a_message_replying_to_nothing_quotes_nothing(handler, stub_app, channels, fake_redis: FakeRedis, pairs):
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION

    await handler(signed_request(pairs))

    (call,) = channels.inbound_calls
    assert call.bridge.reply_to_medium_message_id is None
    (accept,) = stub_app.conversations.accept_calls
    assert accept["reply_to_medium_message_id"] is None


@pytest.mark.usefixtures("whatsapp_sender")
async def test_every_media_item_of_a_whatsapp_reply_hands_accept_the_quoted_sid(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    _patch_stream(monkeypatch, [], [_FakeStream(), _FakeStream()])
    stub_media.ingest_results.extend([_ingested(media_id="C" * 43), _ingested(media_id="D" * 43)])
    pairs = _wa_pairs(
        NumMedia="2",
        MediaUrl0=_MEDIA0,
        MediaContentType0="image/jpeg",
        MediaUrl1=_MEDIA1,
        MediaContentType1="image/jpeg",
    )

    await handler(signed_request(pairs))

    assert [accept["reply_to_medium_message_id"] for accept in stub_app.conversations.accept_calls] == [
        _QUOTED,
        _QUOTED,
    ]


@pytest.mark.usefixtures("whatsapp_sender")
async def test_the_caption_of_a_refused_media_item_of_a_whatsapp_reply_hands_accept_the_quoted_sid(
    handler, stub_app, stub_media, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    _patch_stream(monkeypatch, [], [_FakeStream()])
    stub_media.ingest_results.append(MediaTooLargeError("media exceeds the image cap"))

    await handler(signed_request(_wa_pairs(NumMedia="1", MediaUrl0=_MEDIA0, MediaContentType0="image/jpeg")))

    assert len(stub_app.conversations.rejected_calls) == 1
    (accept,) = stub_app.conversations.accept_calls
    assert accept["text"] == "yes please"
    assert accept["reply_to_medium_message_id"] == _QUOTED
