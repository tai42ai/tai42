"""Pure delivery-executor helpers: long-answer splitting, the signed-callback digest, the
retry backoff, canonical address forms, and the rich-part notification/capability seams."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import time
from typing import cast

import pytest
from tai42_contract.channels import Channel, LinkOption, OptionSection, ReplyOption
from tai42_contract.conversations import AnswerPart
from tai42_contract.interactions.models import LocationElement, MediaItem, MediaKind
from tests._fakes.addressing_channels import AddressingChannel

from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations.address import canonical_address
from tai42_skeleton.conversations.channel_refusal import unsupported_rich_capability
from tai42_skeleton.conversations.delivery import _backoff_seconds, _sign, split_message
from tai42_skeleton.conversations.delivery_channel import _part_notification
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.settings import ConversationsSettings


async def test_delivery_spawn_runs_in_a_fresh_root_context():
    # A delivery task is a root of execution (reached from a done-callback that runs in the
    # caller's captured context): a ContextVar set by the spawner does not leak into it.
    probe: contextvars.ContextVar[str] = contextvars.ContextVar("delivery_probe", default="default")
    seen: dict = {}

    async def _coro() -> None:
        seen["probe"] = probe.get()

    before = set(delivery_module._DELIVERY_TASKS)
    token = probe.set("spawner-value")
    try:
        delivery_module._spawn(_coro())
    finally:
        probe.reset(token)
    spawned = delivery_module._DELIVERY_TASKS - before
    await asyncio.gather(*spawned)

    assert seen["probe"] == "default"


def test_split_short_message_is_one_chunk():
    assert split_message("hello", 100) == ["hello"]


def test_split_preserves_and_reorders_nothing():
    text = "word " * 100  # 500 chars
    chunks = split_message(text, 40)
    assert all(len(c) <= 40 for c in chunks)
    assert "".join(chunks) == text
    assert len(chunks) > 1


def test_split_hard_cuts_an_unbreakable_run():
    text = "x" * 90
    chunks = split_message(text, 40)
    assert chunks == ["x" * 40, "x" * 40, "x" * 10]
    assert "".join(chunks) == text


def test_split_rejects_nonpositive_limit():
    with pytest.raises(ValueError, match="must be positive"):
        split_message("hi", 0)


def test_sign_is_hmac_sha256_hex_with_prefix():
    body = b'{"answer":"hi"}'
    signature = _sign("s3cr3t", body)
    assert signature.startswith("sha256=")
    expected = hmac.new(b"s3cr3t", body, hashlib.sha256).hexdigest()
    assert signature == f"sha256={expected}"


def test_backoff_is_exponential_and_capped(monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_BACKOFF_BASE_SECONDS", "8")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_BACKOFF_MAX_SECONDS", "900")
    settings = ConversationsSettings()
    assert _backoff_seconds(settings, 1) == 8
    assert _backoff_seconds(settings, 2) == 16
    assert _backoff_seconds(settings, 3) == 32
    # Capped.
    assert _backoff_seconds(settings, 20) == 900


def test_canonical_address_trims_and_rejects_blank():
    assert canonical_address("  +1555  ") == "+1555"
    with pytest.raises(ValueError, match="non-blank"):
        canonical_address("   ")


# -- rich-part seams: the schema field on a delivered part -----------------------


_FORM_SCHEMA = {"type": "object", "properties": {"name": {"type": "string"}}}


def _channel_record() -> ConversationRecord:
    now = time.time()
    return ConversationRecord(
        message_id="m1",
        route_name="line",
        door="channel:twilio",
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        our_identity="+15550001111",
        origin="client",
        inbound_text="hi",
        delivery_status=DeliveryStatus.PENDING_DELIVERY,
        answer_status="answered",
        answer="fill this in",
        created_at=now,
        updated_at=now,
    )


def test_part_notification_schema_rides_the_final_chunk_only():
    # The part's rich fields land with its FINAL chunk (its completed message); an earlier
    # chunk of a multi-chunk part is plain text — the schema follows the same rule.
    part = AnswerPart(message="fill this in", schema=_FORM_SCHEMA)
    record = _channel_record()
    early = _part_notification(part, "fill th", record, final=False)
    assert early.schema is None
    last = _part_notification(part, "is in", record, final=True)
    assert last.schema == _FORM_SCHEMA


def test_part_notification_form_prefill_rides_the_final_chunk():
    # A form part's per-send prefill (values + options) and step layout reach the form send
    # on the FINAL chunk, so the channel opens the form already filled in; an earlier chunk
    # carries neither.
    from tai42_contract.interactions.models import FieldElement, FormData, FormPage

    part = AnswerPart(
        message="fill this in",
        schema=_FORM_SCHEMA,
        data=FormData(values={"name": "Ada"}),
        pages=[FormPage(title="Details", elements=[FieldElement(kind="field", name="name")])],
    )
    record = _channel_record()
    early = _part_notification(part, "fill th", record, final=False)
    assert early.data is None
    assert early.pages is None
    last = _part_notification(part, "is in", record, final=True)
    assert last.data is not None
    assert last.data.values == {"name": "Ada"}
    assert last.pages is not None
    assert last.pages[0].field_names == ("name",)


def test_part_notification_form_tag_rides_the_final_chunk_only():
    # A form part's caller-set opaque per-send tag reaches the form send on the FINAL chunk
    # beside its schema; an earlier chunk of a multi-chunk part carries neither.
    part = AnswerPart(message="fill this in", schema=_FORM_SCHEMA, form_tag="ref-42")
    record = _channel_record()
    early = _part_notification(part, "fill th", record, final=False)
    assert early.form_tag is None
    last = _part_notification(part, "is in", record, final=True)
    assert last.form_tag == "ref-42"


def test_part_notification_time_zone_rides_the_final_chunk_only():
    part = AnswerPart(message="fill this in", schema=_FORM_SCHEMA, time_zone="Asia/Jerusalem")
    record = _channel_record()
    assert _part_notification(part, "fill th", record, final=False).time_zone is None
    assert _part_notification(part, "is in", record, final=True).time_zone == "Asia/Jerusalem"


def test_reply_part_bad_prefill_is_refused_loudly():
    # A tool's reply array whose form part carries a prefill value that fails the
    # schema is refused at the parse seam, so a partly filled form is never stored or sent.
    from tai42_skeleton.conversations.turn.route_reply import _checked_reply_parts

    with pytest.raises(ValueError, match="must be a string"):
        _checked_reply_parts([{"message": "fill this in", "schema": _FORM_SCHEMA, "data": {"values": {"name": 42}}}])


class _PlainChannel(AddressingChannel):
    async def notify(self, notification):
        return self.outcome(notification, [])


class _FormChannel(_PlainChannel):
    supports_form_notifications = True


def test_unsupported_rich_capability_names_form():
    # A part carrying a schema to a channel without supports_form_notifications is
    # unrenderable — the executor refuses the record, naming the form capability. The
    # fakes carry only ``notify`` (the one method the walk's channel touches), cast to
    # the protocol as the notify-door tests do.
    part = AnswerPart(message="fill this in", schema=_FORM_SCHEMA)
    assert unsupported_rich_capability(cast("Channel", _PlainChannel()), [part]) == "form"
    assert unsupported_rich_capability(cast("Channel", _FormChannel()), [part]) is None
    assert unsupported_rich_capability(cast("Channel", _PlainChannel()), [AnswerPart(message="plain")]) is None


# -- rich-part seams: the extended vocabulary (location / options / sections / header/footer) ---


_IMG = MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/i.png")


class _RichChannel(_PlainChannel):
    supports_media_notifications = True
    supports_location_notifications = True
    supports_interactive_notifications = True
    supports_template_notifications = True
    supports_form_notifications = True


def test_part_notification_maps_every_new_field_on_the_final_chunk():
    # 1:1 mapping: every AnswerPart content/interactive field lands on the notification's FINAL
    # chunk and is absent on an earlier chunk.
    part = AnswerPart(
        message="menu",
        sections=[OptionSection(title="Fruit", rows=[ReplyOption(text="Apple", description="crisp")])],
        header=_IMG,
        footer="tap one",
    )
    record = _channel_record()
    early = _part_notification(part, "me", record, final=False)
    assert early.sections is None
    assert early.header is None
    assert early.footer is None
    last = _part_notification(part, "nu", record, final=True)
    assert last.sections == part.sections
    assert last.header == _IMG
    assert last.footer == "tap one"


def test_part_notification_maps_location_and_link_options():
    part = AnswerPart(
        message="here",
        location=LocationElement(latitude=1.0, longitude=2.0, name="HQ"),
        options=[LinkOption(label="Map", url="https://maps.example/hq")],
    )
    record = _channel_record()
    last = _part_notification(part, "here", record, final=True)
    assert last.location == part.location
    assert last.options == part.options


def test_unsupported_rich_capability_names_location_and_sections():
    location_part = AnswerPart(message="here", location=LocationElement(latitude=1.0, longitude=2.0))
    assert unsupported_rich_capability(cast("Channel", _PlainChannel()), [location_part]) == "location"
    assert unsupported_rich_capability(cast("Channel", _RichChannel()), [location_part]) is None

    sections_part = AnswerPart(message="menu", sections=[OptionSection(title="s", rows=[ReplyOption(text="r")])])
    assert unsupported_rich_capability(cast("Channel", _PlainChannel()), [sections_part]) == "interactive sections"
    assert unsupported_rich_capability(cast("Channel", _RichChannel()), [sections_part]) is None


def test_unsupported_rich_capability_ignores_header_and_footer():
    # A header/footer is a pure enhancement of an already-gated interactive message; a channel
    # with interactive support but no special header handling still renders the part.
    part = AnswerPart(message="menu", options=[ReplyOption(text="a")], header=_IMG, footer="f")
    assert unsupported_rich_capability(cast("Channel", _RichChannel()), [part]) is None
