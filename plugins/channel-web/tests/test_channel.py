"""``WebChannel``'s sends — recipient splitting, reserve-before-append ordering, the
release-on-append-failure path, the settled frame of a question that ended elsewhere, the
notify cards, and the emoji put on the visitor's message."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from tai42_contract.channels import (
    ChannelDeliveryError,
    ChannelNotification,
    ChannelSettlement,
    ChannelTemplate,
    LinkOption,
    MessageReaction,
    OptionSection,
    ReplyOption,
    SettlementEnd,
)
from tai42_contract.interactions.models import (
    DisplayBlock,
    FieldElement,
    FormData,
    FormOption,
    FormPage,
    FormReactions,
    LocationElement,
    MediaItem,
    MediaKind,
)

from tai42_channel_web import channel as channel_module
from tai42_channel_web.channel import WebChannel
from tai42_channel_web.store.transcript import transcript_order

from .conftest import (
    CALLBACK,
    IDENTITY,
    TRANSCRIPT_KEY,
    VISITOR_ID,
    FakePipeline,
    FakeRedis,
    _set_own,
    make_delivery,
    make_notification,
    only_transcript_entry,
)

pytestmark = pytest.mark.usefixtures("web_env")

_QUESTION_KEY = "channel:web:question:int-1"
_END_KEY = "channel:web:question-end:int-1"


async def test_deliver_reserves_record_and_appends_question(fake_redis: FakeRedis):
    await WebChannel().deliver(make_delivery())

    record = json.loads(fake_redis.store[_QUESTION_KEY])
    assert record == {
        "callback_url": CALLBACK,
        "identity": IDENTITY,
        "address": VISITOR_ID,
        "timeout_at": record["timeout_at"],
        "sensitive": False,
        "restores": 0,
    }
    payload = only_transcript_entry(fake_redis)
    assert payload["interaction_id"] == "int-1"
    assert payload["question"] == "Deploy to prod?"


async def test_deliver_from_a_conversations_identity_reaches_its_bare_visitor(fake_redis: FakeRedis):
    outcome = await WebChannel().deliver(make_delivery(recipient=VISITOR_ID, sender_identity=IDENTITY))

    record = json.loads(fake_redis.store[_QUESTION_KEY])
    assert (record["identity"], record["address"]) == (IDENTITY, VISITOR_ID)
    payload = only_transcript_entry(fake_redis)
    assert payload["interaction_id"] == "int-1"
    assert (outcome.our_identity, outcome.address) == (IDENTITY, VISITOR_ID)


async def test_deliver_reserves_before_appending(fake_redis: FakeRedis):
    await WebChannel().deliver(make_delivery())
    kinds = [name for name, _ in fake_redis.events]
    assert kinds.index("redis_set") < kinds.index("redis_xadd")


@pytest.mark.parametrize(
    ("answer_format", "options"),
    [("text", None), ("confirm", None), ("external", None), ("select", ["a", "b"])],
)
async def test_deliver_accepts_all_four_formats(fake_redis: FakeRedis, answer_format: str, options: list[str] | None):
    await WebChannel().deliver(make_delivery(answer_format=answer_format, options=options))
    payload = only_transcript_entry(fake_redis)
    assert payload["answer_format"] == answer_format
    assert payload["options"] == options


@pytest.mark.parametrize("answer_format", ["text", "confirm", "select"])
async def test_deliver_keeps_the_callback_ticket_off_the_transcript(fake_redis: FakeRedis, answer_format: str):
    # The frame is persisted for the transcript TTL and shipped to the browser; the
    # callback url is a bearer ticket, and only the external widget needs to open it.
    options = ["a", "b"] if answer_format == "select" else None
    await WebChannel().deliver(make_delivery(answer_format=answer_format, options=options))
    assert "callback_url" not in only_transcript_entry(fake_redis)
    # It is still recorded server-side, where the answer door claims from.
    assert json.loads(fake_redis.store[_QUESTION_KEY])["callback_url"] == CALLBACK


async def test_deliver_ships_the_callback_ticket_to_the_external_widget(fake_redis: FakeRedis):
    await WebChannel().deliver(make_delivery(answer_format="external"))
    assert only_transcript_entry(fake_redis)["callback_url"] == CALLBACK


async def test_deliver_reserves_a_record_with_no_callback_url_for_an_external_question(fake_redis: FakeRedis):
    # An external question is completed at the page its widget opens and never answered
    # through this plugin's doors; its record is held for its settle alone.
    await WebChannel().deliver(make_delivery(answer_format="external"))
    assert json.loads(fake_redis.store[_QUESTION_KEY])["callback_url"] is None
    assert only_transcript_entry(fake_redis)["interaction_id"] == "int-1"


def _settled_frames(fake: FakeRedis) -> list[dict]:
    return [
        json.loads(fields["data"]) for _, fields in fake.streams[TRANSCRIPT_KEY] if fields["event"] == "chat.settled"
    ]


_DEADLINE = datetime.now(UTC) + timedelta(hours=1)


def _settlement(end: SettlementEnd, interaction_id: str = "int-1") -> ChannelSettlement:
    return ChannelSettlement(
        interaction_id=interaction_id,
        recipient=f"{IDENTITY}:{VISITOR_ID}",
        timeout_at=_DEADLINE,
        end=end,
    )


@pytest.mark.parametrize("end", ["answered", "withdrawn"])
@pytest.mark.parametrize("answer_format", ["external", "text"])
async def test_settle_appends_one_settled_frame_and_claims_the_record(
    fake_redis: FakeRedis, answer_format: str, end: SettlementEnd
):
    await WebChannel().deliver(make_delivery(answer_format=answer_format))

    await WebChannel().settle(_settlement(end))

    (frame,) = _settled_frames(fake_redis)
    assert {key: frame[key] for key in ("interaction_id", "end")} == {"interaction_id": "int-1", "end": end}
    assert "answer" not in frame
    assert _QUESTION_KEY not in fake_redis.store
    # The end is left to the deadline for an answer at the plugin's own door still in flight.
    assert fake_redis.store[_END_KEY] == end
    assert fake_redis.expire_at_ms[_END_KEY] == int(_DEADLINE.timestamp() * 1000)


async def test_a_second_settle_appends_nothing(fake_redis: FakeRedis):
    await WebChannel().deliver(make_delivery(answer_format="external"))
    await WebChannel().settle(_settlement("answered"))

    await WebChannel().settle(_settlement("answered"))

    assert len(_settled_frames(fake_redis)) == 1


async def test_settle_of_a_question_never_reserved_appends_nothing(fake_redis: FakeRedis):
    await WebChannel().settle(_settlement("withdrawn", interaction_id="int-never"))

    assert TRANSCRIPT_KEY not in fake_redis.streams


async def test_settle_of_a_record_that_does_not_exist_writes_the_end_and_reads_in_one_batch_and_opens_no_transaction(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    batches: list[tuple[bool, list[tuple[str, str]]]] = []

    class _LoggedPipeline(FakePipeline):
        async def execute(self) -> list[object]:
            batches.append((self._transaction, [(name, args[0]) for name, args, _ in self._queued]))
            return await super().execute()

    monkeypatch.setattr(
        fake_redis, "pipeline", lambda transaction=True: _LoggedPipeline(fake_redis, transaction=transaction)
    )

    await WebChannel().settle(_settlement("answered", interaction_id="int-never"))

    assert batches == [
        (False, [("set", "channel:web:question-end:int-never"), ("get", "channel:web:question:int-never")])
    ]
    assert fake_redis.expire_at_ms["channel:web:question-end:int-never"] == int(_DEADLINE.timestamp() * 1000)


async def test_settle_after_the_plugin_s_own_answer_appends_nothing(fake_redis: FakeRedis):
    await WebChannel().deliver(make_delivery())
    # The plugin's own answer door takes the record before it claims the answer.
    assert await fake_redis.getdel(_QUESTION_KEY) is not None

    await WebChannel().settle(_settlement("answered"))

    assert _settled_frames(fake_redis) == []


async def test_a_settle_store_fault_raises_a_retryable_delivery_error(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    from redis.exceptions import ConnectionError as RedisConnectionError

    async def _down(key: str) -> str | None:
        raise RedisConnectionError("connection refused")

    monkeypatch.setattr(fake_redis, "get", _down)

    with pytest.raises(ChannelDeliveryError) as excinfo:
        await WebChannel().settle(_settlement("withdrawn"))
    assert excinfo.value.retryable is True


async def test_a_settle_whose_append_fails_keeps_the_record_and_its_retry_lands_the_frame(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    from redis.exceptions import ConnectionError as RedisConnectionError

    await WebChannel().deliver(make_delivery(answer_format="external"))
    working_xadd = fake_redis.xadd

    async def _dropped(*args: object, **kwargs: object) -> str:
        raise RedisConnectionError("connection reset")

    monkeypatch.setattr(fake_redis, "xadd", _dropped)

    with pytest.raises(ChannelDeliveryError) as excinfo:
        await WebChannel().settle(_settlement("answered"))
    assert excinfo.value.retryable is True
    assert _QUESTION_KEY in fake_redis.store
    assert _settled_frames(fake_redis) == []

    monkeypatch.setattr(fake_redis, "xadd", working_xadd)
    await WebChannel().settle(_settlement("answered"))

    (frame,) = _settled_frames(fake_redis)
    assert frame["end"] == "answered"
    assert _QUESTION_KEY not in fake_redis.store


async def test_a_claim_taken_between_the_settle_s_read_and_its_write_appends_nothing(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    await WebChannel().deliver(make_delivery())
    read = fake_redis.get

    async def _read_then_answered(key: str) -> str | None:
        value = await read(key)
        if key == _QUESTION_KEY and value is not None:
            # The plugin's own answer door claims the record right after the settle read it.
            await fake_redis.getdel(key)
        return value

    monkeypatch.setattr(fake_redis, "get", _read_then_answered)

    await WebChannel().settle(_settlement("answered"))

    assert _settled_frames(fake_redis) == []
    assert _QUESTION_KEY not in fake_redis.store


@pytest.mark.parametrize("answer_format", ["text", "external"])
async def test_deliver_refuses_a_question_past_its_deadline_and_appends_nothing(
    fake_redis: FakeRedis, answer_format: str
):
    passed = datetime.now(UTC) - timedelta(seconds=1)
    with pytest.raises(ChannelDeliveryError, match="already passed"):
        await WebChannel().deliver(make_delivery(answer_format=answer_format, timeout_at=passed))
    assert TRANSCRIPT_KEY not in fake_redis.streams
    assert _QUESTION_KEY not in fake_redis.store


_FORM_SCHEMA = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}


def test_web_channel_advertises_form_delivery():
    # The plain class attribute the ask helper reads with ``getattr`` before it
    # routes a form delivery here; absent it, this channel would never receive one.
    assert WebChannel.supports_form_delivery is True


async def test_deliver_ships_the_form_schema_to_the_widget(fake_redis: FakeRedis):
    await WebChannel().deliver(make_delivery(answer_format="form", options=None, schema=_FORM_SCHEMA))
    payload = only_transcript_entry(fake_redis)
    assert payload["answer_format"] == "form"
    assert payload["schema"] == _FORM_SCHEMA


async def test_deliver_ships_the_per_send_data_and_pages_to_the_widget(fake_redis: FakeRedis):
    # The per-send values/options and the step layout ride the SAME chat.question frame
    # the widget reads: values under `data.values`, the choice lists under
    # `data.options` (each `{value, label?}`), and the steps under `pages`.
    schema = {"type": "object", "properties": {"colour": {"type": "string"}, "note": {"type": "string"}}}
    await WebChannel().deliver(
        make_delivery(
            answer_format="form",
            options=None,
            schema=schema,
            data=FormData(values={"note": "hi"}, options={"colour": [FormOption(value="r", label="Red")]}),
            pages=[
                FormPage(title="Pick", elements=[FieldElement(kind="field", name="colour")]),
                FormPage(title="Say", elements=[FieldElement(kind="field", name="note")]),
            ],
        )
    )
    payload = only_transcript_entry(fake_redis)
    assert payload["data"] == {"values": {"note": "hi"}, "options": {"colour": [{"value": "r", "label": "Red"}]}}
    assert payload["pages"] == [
        {"title": "Pick", "elements": [{"kind": "field", "name": "colour"}]},
        {"title": "Say", "elements": [{"kind": "field", "name": "note"}]},
    ]


async def test_deliver_omits_the_optional_form_option_label(fake_redis: FakeRedis):
    # A label-less option carries only its value; the widget shows the value in its place.
    schema = {"type": "object", "properties": {"colour": {"type": "string"}}}
    await WebChannel().deliver(
        make_delivery(
            answer_format="form",
            options=None,
            schema=schema,
            data=FormData(values={}, options={"colour": [FormOption(value="r")]}),
        )
    )
    assert only_transcript_entry(fake_redis)["data"]["options"] == {"colour": [{"value": "r"}]}


async def test_deliver_carries_the_form_option_description(fake_redis: FakeRedis):
    # An option's second line rides the frame under ``description``, beside its value and label;
    # the widget draws it as the option's second line.
    schema = {"type": "object", "properties": {"colour": {"type": "string"}}}
    await WebChannel().deliver(
        make_delivery(
            answer_format="form",
            options=None,
            schema=schema,
            data=FormData(
                values={},
                options={"colour": [FormOption(value="r", label="Red", description="Warm tone")]},
            ),
        )
    )
    assert only_transcript_entry(fake_redis)["data"]["options"] == {
        "colour": [{"value": "r", "label": "Red", "description": "Warm tone"}]
    }


async def test_deliver_omits_the_optional_form_option_description(fake_redis: FakeRedis):
    # An option with no second line carries no ``description`` key — no empty-value shape.
    schema = {"type": "object", "properties": {"colour": {"type": "string"}}}
    await WebChannel().deliver(
        make_delivery(
            answer_format="form",
            options=None,
            schema=schema,
            data=FormData(values={}, options={"colour": [FormOption(value="r", label="Red")]}),
        )
    )
    assert only_transcript_entry(fake_redis)["data"]["options"] == {"colour": [{"value": "r", "label": "Red"}]}


async def test_deliver_omits_form_data_and_pages_when_absent(fake_redis: FakeRedis):
    # A plain form ask (no per-send enrichment, one page) carries neither key.
    await WebChannel().deliver(make_delivery(answer_format="form", options=None, schema=_FORM_SCHEMA))
    payload = only_transcript_entry(fake_redis)
    assert "data" not in payload
    assert "pages" not in payload


async def test_deliver_ships_the_reactions_to_the_widget(fake_redis: FakeRedis):
    # A reacting form's triggers ride the same chat.question frame the widget reads, so it
    # knows which on-change / page-advance / submit events to round-trip to the reaction door.
    schema = {"type": "object", "properties": {"colour": {"type": "string", "enum": ["r", "g"]}}}
    await WebChannel().deliver(
        make_delivery(
            answer_format="form",
            options=None,
            schema=schema,
            reactions=FormReactions(field_changed=["colour"], submitted=True, choices=["colour"]),
        )
    )
    payload = only_transcript_entry(fake_redis)
    assert payload["reactions"] == {
        "field_changed": ["colour"],
        "page_advanced": [],
        "submitted": True,
        "choices": ["colour"],
    }


async def test_deliver_omits_reactions_for_a_static_form(fake_redis: FakeRedis):
    # A static form (no reactions declared) carries no reactions key — today's behavior.
    await WebChannel().deliver(make_delivery(answer_format="form", options=None, schema=_FORM_SCHEMA))
    assert "reactions" not in only_transcript_entry(fake_redis)


async def test_deliver_ships_each_page_elements_in_order_and_the_review_kind(fake_redis: FakeRedis):
    # A page's ordered elements — fields and display blocks among them — and its review kind ride
    # the pages frame in order (an input page omits the default kind, like every other default key).
    schema = {"type": "object", "properties": {"colour": {"type": "string"}, "note": {"type": "string"}}}
    await WebChannel().deliver(
        make_delivery(
            answer_format="form",
            options=None,
            schema=schema,
            pages=[
                FormPage(
                    title="Pick",
                    elements=[
                        DisplayBlock(kind="heading", text="Choose"),
                        FieldElement(kind="field", name="colour"),
                        DisplayBlock(kind="image", slot="preview"),
                        FieldElement(kind="field", name="note"),
                    ],
                ),
                FormPage(title="Review", elements=[], kind="review"),
            ],
        )
    )
    assert only_transcript_entry(fake_redis)["pages"] == [
        {
            "title": "Pick",
            "elements": [
                {"kind": "heading", "text": "Choose"},
                {"kind": "field", "name": "colour"},
                {"kind": "image", "slot": "preview"},
                {"kind": "field", "name": "note"},
            ],
        },
        {"title": "Review", "elements": [], "kind": "review"},
    ]


async def test_deliver_carries_each_page_button_label_when_set_and_omits_it_when_absent(fake_redis: FakeRedis):
    # A page's `button_label` rides the pages frame when the sender set one (the widget
    # labels the step's primary button with it); a page that sets none carries no
    # `button_label` key, like every other default/absent frame key.
    schema = {"type": "object", "properties": {"colour": {"type": "string"}, "note": {"type": "string"}}}
    await WebChannel().deliver(
        make_delivery(
            answer_format="form",
            options=None,
            schema=schema,
            pages=[
                FormPage(title="Pick", elements=[FieldElement(kind="field", name="colour")], button_label="Next step"),
                FormPage(title="Say", elements=[FieldElement(kind="field", name="note")]),
            ],
        )
    )
    assert only_transcript_entry(fake_redis)["pages"] == [
        {"title": "Pick", "elements": [{"kind": "field", "name": "colour"}], "button_label": "Next step"},
        {"title": "Say", "elements": [{"kind": "field", "name": "note"}]},
    ]


async def test_deliver_carries_on_property_date_and_visibility_keys_unchanged(fake_redis: FakeRedis):
    # Date bounds and the visibleWhen predicate live ON the schema property; the frame
    # carries the schema verbatim, so they reach the widget unchanged (no re-shaping).
    schema = {
        "type": "object",
        "properties": {
            "when": {"type": "string", "format": "date", "minDate": "2026-01-01", "maxDate": "2026-12-31"},
            "note": {"type": "string", "visibleWhen": {"field": "when", "notEmpty": True}},
        },
    }
    await WebChannel().deliver(make_delivery(answer_format="form", options=None, schema=schema))
    assert only_transcript_entry(fake_redis)["schema"] == schema


@pytest.mark.parametrize("answer_format", ["text", "confirm", "select", "external"])
async def test_deliver_keeps_the_schema_off_a_non_form_widget(fake_redis: FakeRedis, answer_format: str):
    # The schema is carried only for the form widget that renders it; every other
    # format has none, so the key is absent from the frame.
    options = ["a", "b"] if answer_format == "select" else None
    await WebChannel().deliver(make_delivery(answer_format=answer_format, options=options))
    assert "schema" not in only_transcript_entry(fake_redis)


async def test_deliver_carries_question_media_in_the_frame(fake_redis: FakeRedis):
    # A question's display media rides the chat.question frame in order, in the SAME
    # {kind, url, caption?} shape a chat.media card carries — so the page renders it
    # with the same media-card component; an image inline, a link as a safe anchor.
    await WebChannel().deliver(
        make_delivery(
            answer_format="text",
            media=[
                MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/a.png", caption="a shot"),
                MediaItem(kind=MediaKind.LINK, url="https://docs.example/p", caption="the doc"),
            ],
        )
    )
    payload = only_transcript_entry(fake_redis)
    assert payload["media"] == [
        {"kind": "image", "url": "https://cdn.example/a.png", "caption": "a shot"},
        {"kind": "link", "url": "https://docs.example/p", "caption": "the doc"},
    ]


async def test_deliver_media_caption_omitted_when_absent(fake_redis: FakeRedis):
    # A captionless item carries no empty caption key — the same frame shape the
    # media-card path emits.
    await WebChannel().deliver(
        make_delivery(answer_format="text", media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/a.png")])
    )
    assert only_transcript_entry(fake_redis)["media"] == [{"kind": "image", "url": "https://cdn.example/a.png"}]


async def test_deliver_without_media_omits_the_key(fake_redis: FakeRedis):
    # No media → the key is absent from the frame (no empty-value shape); regression
    # that a plain text ask is unchanged.
    await WebChannel().deliver(make_delivery(answer_format="text"))
    assert "media" not in only_transcript_entry(fake_redis)


async def test_deliver_media_rides_a_select_question_with_its_options(fake_redis: FakeRedis):
    # Media is orthogonal to the answer widget — a select ask carries both its options
    # and its display media on the one frame.
    await WebChannel().deliver(
        make_delivery(
            answer_format="select",
            options=["a", "b"],
            media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/a.png")],
        )
    )
    payload = only_transcript_entry(fake_redis)
    assert payload["options"] == ["a", "b"]
    assert payload["media"] == [{"kind": "image", "url": "https://cdn.example/a.png"}]


async def test_deliver_refuses_an_identity_the_doors_could_never_read_back(fake_redis: FakeRedis):
    # The split takes the LAST colon, so this leaves the identity ``odd:name`` — which
    # the stream door refuses, so the visitor could never open that transcript and the
    # ask would black-hole. It is refused here instead, loudly, before any write.
    with pytest.raises(ChannelDeliveryError, match="not a usable web route identity"):
        await WebChannel().deliver(make_delivery(recipient=f"odd:name:{VISITOR_ID}"))
    assert not fake_redis.store
    assert not fake_redis.streams


async def test_deliver_refuses_an_over_long_identity(fake_redis: FakeRedis):
    with pytest.raises(ChannelDeliveryError, match="not a usable web route identity"):
        await WebChannel().deliver(make_delivery(recipient=f"{'a' * 257}:{VISITOR_ID}"))
    assert not fake_redis.streams


async def test_notify_refuses_an_identity_the_doors_could_never_read_back(fake_redis: FakeRedis):
    with pytest.raises(ChannelDeliveryError, match="not a usable web route identity"):
        await WebChannel().notify(make_notification(sender_identity=f"{IDENTITY}:extra"))
    assert not fake_redis.streams


async def test_deliver_trims_the_identity_to_the_bridge_canonical_form(fake_redis: FakeRedis):
    # The bridge trims every address, so an untrimmed identity here would key a
    # transcript nothing else ever writes to.
    await WebChannel().deliver(make_delivery(recipient=f"  {IDENTITY}  :{VISITOR_ID}"))
    assert TRANSCRIPT_KEY in fake_redis.streams


async def test_deliver_rejects_a_blank_identity(fake_redis: FakeRedis):
    with pytest.raises(ChannelDeliveryError, match="not a usable web route identity"):
        await WebChannel().deliver(make_delivery(recipient=f"   :{VISITOR_ID}"))


async def test_notify_trims_the_bridge_sender_identity(fake_redis: FakeRedis):
    await WebChannel().notify(make_notification(sender_identity=f" {IDENTITY} "))
    assert TRANSCRIPT_KEY in fake_redis.streams


async def test_deliver_requires_recipient(fake_redis: FakeRedis):
    with pytest.raises(ChannelDeliveryError, match="no recipient requested"):
        await WebChannel().deliver(make_delivery(recipient=None))


async def test_deliver_rejects_recipient_without_identity_and_address(fake_redis: FakeRedis):
    with pytest.raises(ChannelDeliveryError, match="must be '<identity>:<visitor-id>'"):
        await WebChannel().deliver(make_delivery(recipient="usr-only"))


async def test_deliver_releases_its_reservation_under_repeated_cancellation(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # ``CancelledError`` is a BaseException, so an ``except Exception`` unwind misses
    # it and the reservation would sit pinned until its TTL — the visitor sees no
    # question and the id cannot be reserved again.
    appending = asyncio.Event()
    real_delete = fake_redis.delete

    async def _hang(*args: object, **kwargs: object) -> str:
        appending.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")  # pragma: no cover - cancelled above

    async def _round_trip_delete(key: str) -> int:
        # A real DEL suspends on the socket; a plain ``await release_question`` in the
        # unwind is cancelled exactly here, which is what the shield exists for.
        await asyncio.sleep(0)
        return await real_delete(key)

    monkeypatch.setattr(fake_redis, "xadd", _hang)
    monkeypatch.setattr(fake_redis, "delete", _round_trip_delete)
    task = asyncio.create_task(WebChannel().deliver(make_delivery()))
    await appending.wait()

    # A caller that keeps cancelling — a shutdown escalating, a supervisor retrying —
    # delivers a ``CancelledError`` at EVERY await of the unwind. One ``.cancel()``
    # delivers exactly one, which an unshielded release survives by accident.
    while not task.done():
        task.cancel()
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await task

    # The shielded release runs on its own task, so let it finish.
    while channel_module._pending_releases:
        await asyncio.sleep(0)
    assert _QUESTION_KEY not in fake_redis.store


async def test_a_cancellation_after_the_append_keeps_the_reservation(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # Leaving the write-order gate is a suspension point. A cancellation delivered
    # there, with the ``appended`` flag set only AFTER the ``async with``, releases
    # the reservation for a question that is already in the visitor's transcript:
    # they see the ask, and their answer 404s.
    @asynccontextmanager
    async def _cancelled_on_exit(identity: str, address: str) -> AsyncIterator[None]:
        yield
        raise asyncio.CancelledError

    monkeypatch.setattr(channel_module, "transcript_order", _cancelled_on_exit)
    with pytest.raises(asyncio.CancelledError):
        await WebChannel().deliver(make_delivery())

    assert TRANSCRIPT_KEY in fake_redis.streams
    assert _QUESTION_KEY in fake_redis.store


async def test_a_failing_release_never_supersedes_the_error_that_caused_it(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    # The release runs in a ``finally``; raising from there would replace the real
    # failure with a second one and send the caller looking at the wrong thing.
    async def _boom(*args: object, **kwargs: object) -> str:
        raise RuntimeError("xadd down")

    async def _release_boom(key: str) -> int:
        raise RuntimeError("del down")

    monkeypatch.setattr(fake_redis, "xadd", _boom)
    monkeypatch.setattr(fake_redis, "delete", _release_boom)
    with caplog.at_level("ERROR"), pytest.raises(RuntimeError, match="xadd down"):
        await WebChannel().deliver(make_delivery())

    assert any("could not release the reservation" in r.getMessage() for r in caplog.records)


async def test_deliver_releases_reservation_when_append_fails(fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch):
    async def _boom(*args, **kwargs):
        raise RuntimeError("xadd down")

    monkeypatch.setattr(fake_redis, "xadd", _boom)
    with pytest.raises(RuntimeError, match="xadd down"):
        await WebChannel().deliver(make_delivery())
    # The reservation is freed rather than held until its TTL.
    assert _QUESTION_KEY not in fake_redis.store


async def test_a_failed_append_of_an_external_question_releases_its_reservation(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    async def _boom(*args, **kwargs):
        raise RuntimeError("xadd down")

    monkeypatch.setattr(fake_redis, "xadd", _boom)
    with pytest.raises(RuntimeError, match="xadd down"):
        await WebChannel().deliver(make_delivery(answer_format="external"))
    assert _QUESTION_KEY not in fake_redis.store


async def test_notify_appends_out_message_and_returns_id(fake_redis: FakeRedis):
    outcome = await WebChannel().notify(make_notification(message="Working on it."))
    assert len(outcome.message_ids) == 1
    payload = json.loads(fake_redis.streams[TRANSCRIPT_KEY][0][1]["data"])
    assert payload["direction"] == "out"
    assert payload["text"] == "Working on it."
    assert payload["id"] == outcome.message_ids[0]


async def test_notify_without_sender_identity_splits_composite_recipient(fake_redis: FakeRedis):
    # A send outside any conversation carries no sender_identity, so the identity rides in
    # the recipient — the entry must still land on the same transcript.
    outcome = await WebChannel().notify(
        make_notification(sender_identity=None, recipient=f"{IDENTITY}:{VISITOR_ID}", message="No bridge.")
    )
    payload = json.loads(fake_redis.streams[TRANSCRIPT_KEY][0][1]["data"])
    assert payload["text"] == "No bridge."
    assert payload["id"] == outcome.message_ids[0]


async def test_notify_without_sender_identity_rejects_bare_recipient(fake_redis: FakeRedis):
    with pytest.raises(ChannelDeliveryError, match="must be '<identity>:<visitor-id>'"):
        await WebChannel().notify(make_notification(sender_identity=None, recipient=VISITOR_ID))


async def test_notify_requires_recipient(fake_redis: FakeRedis):
    with pytest.raises(ChannelDeliveryError, match="no recipient requested"):
        await WebChannel().notify(make_notification(recipient=None))


async def test_notify_without_sender_identity_requires_recipient(fake_redis: FakeRedis):
    with pytest.raises(ChannelDeliveryError, match="no recipient requested"):
        await WebChannel().notify(make_notification(sender_identity=None, recipient=None))


def _only_media_entry(fake: FakeRedis) -> dict:
    entries = fake.streams[TRANSCRIPT_KEY]
    assert len(entries) == 1
    assert entries[0][1]["event"] == "chat.media"
    return json.loads(entries[0][1]["data"])


async def test_notify_media_appends_one_media_card(fake_redis: FakeRedis):
    # A media notification lands as ONE chat.media card carrying the message text, the
    # image items, and its minted id — no separate chat.message entry.
    outcome = await WebChannel().notify(
        ChannelNotification(
            message="see this",
            recipient=VISITOR_ID,
            sender_identity=IDENTITY,
            media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/p.png", caption="a pattern")],
        )
    )
    payload = _only_media_entry(fake_redis)
    assert payload["id"] == outcome.message_ids[0]
    assert payload["direction"] == "out"
    assert payload["text"] == "see this"
    assert payload["media"] == [{"kind": "image", "url": "https://cdn.example/p.png", "caption": "a pattern"}]
    assert "options" not in payload


async def test_notify_media_only_card_carries_an_empty_text(fake_redis: FakeRedis):
    # A media-only notification (blank message) lands as ONE chat.media card with an EMPTY text —
    # the page renders the media card with no text bubble.
    outcome = await WebChannel().notify(
        ChannelNotification(
            message="",
            recipient=VISITOR_ID,
            sender_identity=IDENTITY,
            media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/p.png", caption="a pattern")],
        )
    )
    payload = _only_media_entry(fake_redis)
    assert payload["id"] == outcome.message_ids[0]
    assert payload["text"] == ""  # no text bubble
    assert payload["media"] == [{"kind": "image", "url": "https://cdn.example/p.png", "caption": "a pattern"}]


async def test_notify_links_only_rides_the_media_array_as_a_card_attachment(fake_redis: FakeRedis):
    # A link item rides the frame's media array as a card link element (the page renders
    # it as a safe anchor); the body is the message unchanged — no appended link lines.
    # A links-only notification therefore still lands as a chat.media frame WITH media
    # present, so the widget's at-least-one-of media/options contract holds.
    await WebChannel().notify(
        ChannelNotification(
            message="see this",
            recipient=VISITOR_ID,
            sender_identity=IDENTITY,
            media=[MediaItem(kind=MediaKind.LINK, url="https://example.com/a", caption="Item A")],
        )
    )
    payload = _only_media_entry(fake_redis)
    assert payload["text"] == "see this"
    assert payload["media"] == [{"kind": "link", "url": "https://example.com/a", "caption": "Item A"}]


async def test_notify_mixed_media_rides_the_array_in_order(fake_redis: FakeRedis):
    # Every media item rides the frame's array in the order it was given — an image as
    # an inline picture, a link as a card link element.
    await WebChannel().notify(
        ChannelNotification(
            message="see this",
            recipient=VISITOR_ID,
            sender_identity=IDENTITY,
            media=[
                MediaItem(kind=MediaKind.LINK, url="https://example.com/a", caption="Item A"),
                MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/p.png"),
            ],
        )
    )
    payload = _only_media_entry(fake_redis)
    assert payload["media"] == [
        {"kind": "link", "url": "https://example.com/a", "caption": "Item A"},
        {"kind": "image", "url": "https://cdn.example/p.png"},
    ]


def test_web_channel_declares_its_reader_fetches_media_from_this_deployment():
    # Without it the platform makes a picture it holds absolute against its public address, or refuses the send.
    assert getattr(WebChannel(), "fetches_media_from_this_deployment", False) is True


async def test_notify_served_reference_image_rides_the_card(fake_redis: FakeRedis):
    # A picture the platform holds arrives as its served reference and rides the frame as it is.
    ref = "/api/interactions/media/" + "m" * 43
    await WebChannel().notify(
        ChannelNotification(
            message="see this",
            recipient=VISITOR_ID,
            sender_identity=IDENTITY,
            media=[MediaItem(kind=MediaKind.IMAGE, url=ref)],
        )
    )
    payload = _only_media_entry(fake_redis)
    assert payload["media"] == [{"kind": "image", "url": ref}]


async def test_notify_options_appends_a_card_with_options(fake_redis: FakeRedis):
    # A text-with-options notification lands as ONE chat.media card. Options are the
    # typed vocabulary now: reply chips (a tap submits their text; an authored id and a
    # secondary description ride the frame) and link-action buttons (a tap opens a url).
    outcome = await WebChannel().notify(
        ChannelNotification(
            message="pick one",
            recipient=VISITOR_ID,
            sender_identity=IDENTITY,
            options=[
                ReplyOption(text="Item A", id="opt-a", description="the first one"),
                ReplyOption(text="Item B"),
                LinkOption(label="Read more", url="https://example.com/more"),
            ],
        )
    )
    payload = _only_media_entry(fake_redis)
    assert payload["id"] == outcome.message_ids[0]
    assert payload["text"] == "pick one"
    assert payload["options"] == [
        {"kind": "reply", "text": "Item A", "description": "the first one", "id": "opt-a"},
        {"kind": "reply", "text": "Item B"},
        {"kind": "link", "label": "Read more", "url": "https://example.com/more"},
    ]
    assert "media" not in payload
    assert "sections" not in payload


async def test_notify_options_and_media_appends_a_card_with_both(fake_redis: FakeRedis):
    await WebChannel().notify(
        ChannelNotification(
            message="a card with a list",
            recipient=VISITOR_ID,
            sender_identity=IDENTITY,
            media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/p.png")],
            options=[ReplyOption(text="Item A")],
        )
    )
    payload = _only_media_entry(fake_redis)
    assert payload["media"] == [{"kind": "image", "url": "https://cdn.example/p.png"}]
    assert payload["options"] == [{"kind": "reply", "text": "Item A"}]


async def test_notify_sections_append_a_card_with_a_sectioned_list(fake_redis: FakeRedis):
    # A sectioned reply list rides the card's ``sections`` key: each section is a title
    # and its non-empty reply rows; options and sections are mutually exclusive, so a
    # sectioned card never carries a flat ``options`` list.
    outcome = await WebChannel().notify(
        ChannelNotification(
            message="choose a slot",
            recipient=VISITOR_ID,
            sender_identity=IDENTITY,
            sections=[
                OptionSection(title="Today", rows=[ReplyOption(text="09:00", id="t-9"), ReplyOption(text="10:00")]),
                OptionSection(title="Tomorrow", rows=[ReplyOption(text="11:00")]),
            ],
        )
    )
    payload = _only_media_entry(fake_redis)
    assert payload["id"] == outcome.message_ids[0]
    assert payload["sections"] == [
        {
            "title": "Today",
            "rows": [{"kind": "reply", "text": "09:00", "id": "t-9"}, {"kind": "reply", "text": "10:00"}],
        },
        {"title": "Tomorrow", "rows": [{"kind": "reply", "text": "11:00"}]},
    ]
    assert "options" not in payload


async def test_notify_header_and_footer_ride_the_interactive_card(fake_redis: FakeRedis):
    # A header (a single display-media item above the body) and a footer (a muted
    # trailing line) compose an interactive card, so they ride WITH options.
    await WebChannel().notify(
        ChannelNotification(
            message="pick one",
            recipient=VISITOR_ID,
            sender_identity=IDENTITY,
            header=MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/banner.png", caption="Banner"),
            footer="Powered by TAI",
            options=[ReplyOption(text="Item A")],
        )
    )
    payload = _only_media_entry(fake_redis)
    assert payload["header"] == {"kind": "image", "url": "https://cdn.example/banner.png", "caption": "Banner"}
    assert payload["footer"] == "Powered by TAI"
    assert payload["options"] == [{"kind": "reply", "text": "Item A"}]


async def test_notify_location_appends_a_card_with_a_map_pin(fake_redis: FakeRedis):
    # A location notification lands as a chat.media card carrying a ``location`` map-pin
    # element (coordinates + any name/address); a content-only location keeps an empty text.
    outcome = await WebChannel().notify(
        ChannelNotification(
            message="",
            recipient=VISITOR_ID,
            sender_identity=IDENTITY,
            location=LocationElement(latitude=51.5074, longitude=-0.1278, name="London", address="Trafalgar Square"),
        )
    )
    payload = _only_media_entry(fake_redis)
    assert payload["id"] == outcome.message_ids[0]
    assert payload["text"] == ""
    assert payload["location"] == {
        "latitude": 51.5074,
        "longitude": -0.1278,
        "name": "London",
        "address": "Trafalgar Square",
    }
    assert "media" not in payload


async def test_notify_document_media_carries_its_filename(fake_redis: FakeRedis):
    # A document media item carries its suggested display filename on the frame, so the
    # page renders a download card labelled by it; video/audio ride as their own kinds.
    await WebChannel().notify(
        ChannelNotification(
            message="the report",
            recipient=VISITOR_ID,
            sender_identity=IDENTITY,
            media=[
                MediaItem(
                    kind=MediaKind.DOCUMENT, url="https://cdn.example/r.pdf", caption="Q3", filename="report.pdf"
                ),
                MediaItem(kind=MediaKind.VIDEO, url="https://cdn.example/clip.mp4"),
                MediaItem(kind=MediaKind.AUDIO, url="https://cdn.example/note.mp3"),
            ],
        )
    )
    payload = _only_media_entry(fake_redis)
    assert payload["media"] == [
        {"kind": "document", "url": "https://cdn.example/r.pdf", "caption": "Q3", "filename": "report.pdf"},
        {"kind": "video", "url": "https://cdn.example/clip.mp4"},
        {"kind": "audio", "url": "https://cdn.example/note.mp3"},
    ]


def _only_form_entry(fake: FakeRedis) -> dict:
    entries = fake.streams[TRANSCRIPT_KEY]
    assert len(entries) == 1
    assert entries[0][1]["event"] == "chat.form"
    return json.loads(entries[0][1]["data"])


def _only_form_record(fake: FakeRedis) -> tuple[str, dict]:
    keys = [key for key in fake.store if key.startswith("channel:web:form:")]
    assert len(keys) == 1
    token = keys[0].removeprefix("channel:web:form:")
    return token, json.loads(fake.store[keys[0]])


def test_web_channel_advertises_form_notifications():
    # The plain class attribute the central notify_user capability guard reads before
    # it dispatches a schema notification here; absent it, this channel never
    # receives one.
    assert WebChannel.supports_form_notifications is True


async def test_notify_schema_appends_form_card_and_writes_token_record(fake_redis: FakeRedis):
    # An ask-less form lands as ONE chat.form card carrying the prompt, the schema and
    # a server-minted submission token; the token record is what the submission door
    # later resolves — {identity, address, schema, message}, aging out with the card
    # (TTL = the transcript TTL, so a card still in the replay buffer is answerable).
    outcome = await WebChannel().notify(make_notification(message="Fill this in", schema=_FORM_SCHEMA))

    payload = _only_form_entry(fake_redis)
    token, record = _only_form_record(fake_redis)
    assert payload == {
        "id": outcome.message_ids[0],
        "text": "Fill this in",
        "schema": _FORM_SCHEMA,
        "token": token,
        "ts": payload["ts"],
    }
    assert len(token) == 32  # uuid4().hex — server-minted, never caller-supplied
    assert record == {
        "identity": IDENTITY,
        "address": VISITOR_ID,
        "schema": _FORM_SCHEMA,
        "message": "Fill this in",
        # No caller-set tag on this send: stored as null, never absent.
        "form_tag": None,
        "time_zone": None,
    }
    assert fake_redis.ttls[f"channel:web:form:{token}"] == 30 * 86400


async def test_notify_schema_stores_the_form_tag_on_the_record_not_the_frame(fake_redis: FakeRedis):
    # The caller-set opaque per-send tag is kept server-side on the submission record so it
    # round-trips on submit; the browser-facing chat.form frame NEVER carries it.
    await WebChannel().notify(make_notification(message="Fill this in", schema=_FORM_SCHEMA, form_tag="ref-42"))

    payload = _only_form_entry(fake_redis)
    assert "form_tag" not in payload  # the frame the browser reads never carries the tag
    _token, record = _only_form_record(fake_redis)
    assert record["form_tag"] == "ref-42"  # the server-side record carries it for the submit round-trip


async def test_notify_schema_stores_the_forms_time_zone_on_the_record(fake_redis: FakeRedis):
    await WebChannel().notify(make_notification(message="Fill this in", schema=_FORM_SCHEMA, time_zone="Europe/Paris"))
    _token, record = _only_form_record(fake_redis)
    assert record["time_zone"] == "Europe/Paris"


async def test_notify_ask_less_form_card_is_unbroken_by_the_new_optional_fields(fake_redis: FakeRedis):
    # An ask-less form is async-only's opposite — a notification, never a reacting form — so
    # its card never carries reactions. The new optional page fields (display blocks, review
    # kind) ride its pages frame unchanged, and the card is otherwise exactly as before.
    schema = {"type": "object", "properties": {"colour": {"type": "string"}}}
    await WebChannel().notify(
        make_notification(
            message="Pick one",
            schema=schema,
            pages=[
                FormPage(
                    title="Pick",
                    elements=[
                        DisplayBlock(kind="body", text="Choose a colour"),
                        FieldElement(kind="field", name="colour"),
                    ],
                ),
                FormPage(title="Review", elements=[], kind="review"),
            ],
        )
    )
    payload = _only_form_entry(fake_redis)
    assert "reactions" not in payload
    assert payload["pages"] == [
        {
            "title": "Pick",
            "elements": [{"kind": "body", "text": "Choose a colour"}, {"kind": "field", "name": "colour"}],
        },
        {"title": "Review", "elements": [], "kind": "review"},
    ]


async def test_notify_schema_writes_the_record_before_the_frame(fake_redis: FakeRedis):
    # Record first, frame second: the moment the card is replayable the submission
    # door must already resolve its token — the reserve-before-append rule questions
    # follow, for the same race.
    await WebChannel().notify(make_notification(schema=_FORM_SCHEMA))
    kinds = [name for name, _ in fake_redis.events]
    assert kinds.index("redis_set") < kinds.index("redis_xadd")


async def test_notify_schema_with_media_rides_the_same_card(fake_redis: FakeRedis):
    # Media is allowed beside a form (options are impossible by contract): the items
    # ride the chat.form frame in the SAME shape a chat.media card carries.
    await WebChannel().notify(
        make_notification(
            schema=_FORM_SCHEMA,
            media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/p.png", caption="a pattern")],
        )
    )
    payload = _only_form_entry(fake_redis)
    assert payload["schema"] == _FORM_SCHEMA
    assert payload["media"] == [{"kind": "image", "url": "https://cdn.example/p.png", "caption": "a pattern"}]


async def test_notify_form_prefill_data_and_pages_ride_the_card(fake_redis: FakeRedis):
    # An ask-less form opens ALREADY FILLED IN: the per-send values/options and the step
    # layout ride the SAME chat.form frame the deliver path uses — values under
    # `data.values`, choice lists under `data.options`, steps under `pages`.
    schema = {"type": "object", "properties": {"colour": {"type": "string"}, "note": {"type": "string"}}}
    await WebChannel().notify(
        make_notification(
            message="Fill this in",
            schema=schema,
            data=FormData(values={"note": "hi"}, options={"colour": [FormOption(value="r", label="Red")]}),
            pages=[
                FormPage(title="Pick", elements=[FieldElement(kind="field", name="colour")]),
                FormPage(title="Say", elements=[FieldElement(kind="field", name="note")]),
            ],
        )
    )
    payload = _only_form_entry(fake_redis)
    assert payload["data"] == {"values": {"note": "hi"}, "options": {"colour": [{"value": "r", "label": "Red"}]}}
    assert payload["pages"] == [
        {"title": "Pick", "elements": [{"kind": "field", "name": "colour"}]},
        {"title": "Say", "elements": [{"kind": "field", "name": "note"}]},
    ]


async def test_notify_form_omits_data_and_pages_when_absent(fake_redis: FakeRedis):
    # A plain ask-less form (no per-send enrichment, one page) carries neither key.
    await WebChannel().notify(make_notification(message="Fill this in", schema=_FORM_SCHEMA))
    payload = _only_form_entry(fake_redis)
    assert "data" not in payload
    assert "pages" not in payload


async def test_notify_schema_without_media_omits_the_key(fake_redis: FakeRedis):
    await WebChannel().notify(make_notification(schema=_FORM_SCHEMA))
    payload = _only_form_entry(fake_redis)
    assert "media" not in payload
    assert "location" not in payload


async def test_notify_schema_with_location_rides_the_form_card(fake_redis: FakeRedis):
    # A location may ride a form card (schema excludes options/sections, not location):
    # the map-pin element renders alongside the fillable fields.
    await WebChannel().notify(
        make_notification(schema=_FORM_SCHEMA, location=LocationElement(latitude=51.5, longitude=-0.12, name="London"))
    )
    payload = _only_form_entry(fake_redis)
    assert payload["schema"] == _FORM_SCHEMA
    assert payload["location"] == {"latitude": 51.5, "longitude": -0.12, "name": "London"}


async def test_notify_schema_without_sender_identity_splits_composite_recipient(fake_redis: FakeRedis):
    # The notify_user door sets no sender_identity, so the identity rides in the
    # recipient — the card and its token record must still land on the same pair.
    await WebChannel().notify(
        make_notification(sender_identity=None, recipient=f"{IDENTITY}:{VISITOR_ID}", schema=_FORM_SCHEMA)
    )
    assert TRANSCRIPT_KEY in fake_redis.streams
    _, record = _only_form_record(fake_redis)
    assert record["identity"] == IDENTITY
    assert record["address"] == VISITOR_ID


async def test_notify_schema_and_options_rejected_at_contract(fake_redis: FakeRedis):
    # One message, one interactive surface: the contract refuses schema+options
    # BEFORE any channel is reached, so a chat.form card never carries chips.
    with pytest.raises(ValidationError, match="mutually exclusive"):
        ChannelNotification(
            message="x",
            recipient=VISITOR_ID,
            sender_identity=IDENTITY,
            schema=_FORM_SCHEMA,
            options=[ReplyOption(text="Item A")],
        )


async def test_notify_options_and_template_rejected_at_contract(fake_redis: FakeRedis):
    # The contract refuses options+template BEFORE the channel is reached.
    with pytest.raises(ValidationError, match="mutually exclusive"):
        ChannelNotification(
            message="x",
            recipient=VISITOR_ID,
            sender_identity=IDENTITY,
            options=[ReplyOption(text="Item A")],
            template=ChannelTemplate(name="welcome", language="en"),
        )


async def test_notify_refuses_template(fake_redis: FakeRedis):
    notification = ChannelNotification(
        message="hello",
        recipient=VISITOR_ID,
        sender_identity=IDENTITY,
        template=ChannelTemplate(name="welcome", language="en"),
    )
    with pytest.raises(NotImplementedError, match="no vendor templates"):
        await WebChannel().notify(notification)


async def test_a_form_record_lives_as_long_as_the_chat_s_own_transcript(fake_redis: FakeRedis):
    await _set_own(transcript_ttl_seconds=3600)
    await WebChannel().notify(make_notification(schema=_FORM_SCHEMA))
    token, _ = _only_form_record(fake_redis)
    assert fake_redis.ttls[f"channel:web:form:{token}"] == 3600
    assert fake_redis.ttls[TRANSCRIPT_KEY] == 3600


def _message_reaction(**overrides: str) -> MessageReaction:
    fields = {"recipient": VISITOR_ID, "sender_identity": IDENTITY, "medium_message_id": "web-1", "emoji": "👍"}
    return MessageReaction(**{**fields, **overrides})


def test_web_channel_advertises_message_reactions():
    assert WebChannel.supports_message_reactions is True


async def test_react_to_message_appends_the_out_frame_to_the_pair_it_is_addressed_to(fake_redis: FakeRedis):
    await WebChannel().react_to_message(_message_reaction())

    assert list(fake_redis.streams) == [TRANSCRIPT_KEY]
    ((_, fields),) = fake_redis.streams[TRANSCRIPT_KEY]
    assert fields["event"] == "chat.message_reaction"
    payload = json.loads(fields["data"])
    assert payload == {
        "id": payload["id"],
        "ts": payload["ts"],
        "message_id": "web-1",
        "direction": "out",
        "emoji": "👍",
        "removed": False,
    }


async def test_react_to_message_waits_for_the_conversations_write_order(fake_redis: FakeRedis):
    async with transcript_order(IDENTITY, VISITOR_ID):
        reacting = asyncio.create_task(WebChannel().react_to_message(_message_reaction()))
        for _ in range(5):
            await asyncio.sleep(0)
        assert TRANSCRIPT_KEY not in fake_redis.streams
    await reacting
    assert len(fake_redis.streams[TRANSCRIPT_KEY]) == 1


async def test_react_to_message_refuses_an_identity_the_doors_could_never_read_back(fake_redis: FakeRedis):
    with pytest.raises(ChannelDeliveryError):
        await WebChannel().react_to_message(_message_reaction(sender_identity="site:alpha"))
    assert fake_redis.streams == {}


async def test_a_reaction_store_fault_raises_a_retryable_delivery_error(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    from redis.exceptions import ConnectionError as RedisConnectionError

    async def _down(*args: object, **kwargs: object) -> str:
        raise RedisConnectionError("connection refused")

    monkeypatch.setattr(fake_redis, "xadd", _down)

    with pytest.raises(ChannelDeliveryError) as excinfo:
        await WebChannel().react_to_message(_message_reaction())
    assert excinfo.value.retryable is True
