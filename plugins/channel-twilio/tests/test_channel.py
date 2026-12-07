"""``TwilioChannel.deliver`` and ``TwilioChannel.notify`` — outbound form
payload, tier split, reservation ordering, and the correlation-free notify path."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from tai42_contract.channels import ChannelDeliveryError, ChannelInputError, ChannelNotification, Correlation
from tai42_contract.interactions.models import (
    AnswerMismatchPolicy,
    AnswerWording,
    ChoiceWording,
    LineWording,
    MediaItem,
    MediaKind,
    Wording,
)
from tai42_kit.clients.testing import queued_response
from tai42_kit.conversations.pending_reply import PendingReplyExistsError

from tai42_channel_twilio.channel import TwilioChannel
from tai42_channel_twilio.correlation import correlation_key

from .conftest import FakeHttpx, FakeRedis, make_delivery

pytestmark = pytest.mark.usefixtures("twilio_env")

# The deadline the settled questions were delivered with.
_DEADLINE = datetime.now(UTC) + timedelta(minutes=5)
_ACCOUNT_SID = "ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
_MESSAGES_URL = f"https://api.twilio.com/2010-04-01/Accounts/{_ACCOUNT_SID}/Messages.json"


def _accepted() -> httpx.Response:
    return queued_response(201, json={"sid": "SM123"})


async def test_deliver_sends_exact_outbound_form(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await TwilioChannel().deliver(make_delivery())

    assert len(fake_httpx.calls) == 1
    call = fake_httpx.calls[0]
    assert call["url"] == _MESSAGES_URL
    assert call["data"] == {"To": "+15550000002", "From": "+15550000001", "Body": "Deploy to prod?"}
    # HTTP Basic auth pair — httpx encodes it as Authorization: Basic base64(sid:token).
    assert call["auth"] == (_ACCOUNT_SID, "testtoken")


async def test_messages_url_derives_from_api_base_url(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    # An overridden CHANNEL_TWILIO_API_BASE_URL (a stub origin in e2e) is where
    # the Messages endpoint is addressed — the send URL derives from the setting.
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("CHANNEL_TWILIO_API_BASE_URL", "http://127.0.0.1:9098")
    reset_all_settings()
    fake_httpx.responses.append(_accepted())

    await TwilioChannel().deliver(make_delivery())

    assert fake_httpx.calls[0]["url"] == f"http://127.0.0.1:9098/Accounts/{_ACCOUNT_SID}/Messages.json"


async def test_select_rendering_numbers_options(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await TwilioChannel().deliver(
        make_delivery(answer_format="select", options=["staging", "production"], question="Which env?")
    )

    body = fake_httpx.calls[0]["data"]["Body"]
    assert body == "Which env?\n1. staging\n2. production\nReply with the text of one option."


async def test_select_reply_hint_uses_caller_wording(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # The numbered-options hint is the caller's ``wording.choice.reply_hint`` when set.
    fake_httpx.responses.append(_accepted())

    await TwilioChannel().deliver(
        make_delivery(
            answer_format="select",
            options=["staging", "production"],
            question="Which env?",
            wording=Wording(choice=ChoiceWording(reply_hint="Text one of the numbers above.")),
        )
    )

    body = fake_httpx.calls[0]["data"]["Body"]
    assert body == "Which env?\n1. staging\n2. production\nText one of the numbers above."


async def test_text_with_options_reply_hint_uses_caller_wording(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A text ask carrying suggested options also draws the numbered hint — the caller's word.
    fake_httpx.responses.append(_accepted())

    await TwilioChannel().deliver(
        make_delivery(
            answer_format="text",
            options=["yes", "no"],
            question="Pick one:",
            wording=Wording(choice=ChoiceWording(reply_hint="Type one option.")),
        )
    )

    body = fake_httpx.calls[0]["data"]["Body"]
    assert body == "Pick one:\n1. yes\n2. no\nType one option."


async def test_text_without_options_draws_no_reply_hint(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A text ask with no suggested options lists no choices and draws no hint at all.
    fake_httpx.responses.append(_accepted())

    await TwilioChannel().deliver(make_delivery(answer_format="text", question="Free text?"))

    assert fake_httpx.calls[0]["data"]["Body"] == "Free text?"


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_tier1_link_line_defaults_when_no_wording(
    answer_format: str, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # Absent ``wording.lines.answer_link``, the link line is the platform default with the
    # callback url substituted for ``{url}``.
    fake_httpx.responses.append(_accepted())

    delivery = make_delivery(answer_format=answer_format)
    await TwilioChannel().deliver(delivery)

    body = fake_httpx.calls[0]["data"]["Body"]
    assert body == f"Deploy to prod?\n\nAnswer here: {delivery.callback_url}"


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_tier1_link_line_uses_caller_wording_with_url_substituted(
    answer_format: str, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # The link line is the caller's ``wording.lines.answer_link`` with ``{url}`` replaced by
    # the callback url (a plain substitution, so the token may sit anywhere in the sentence).
    fake_httpx.responses.append(_accepted())

    delivery = make_delivery(
        answer_format=answer_format,
        wording=Wording(lines=LineWording(answer_link="Tap {url} to reply.")),
    )
    await TwilioChannel().deliver(delivery)

    body = fake_httpx.calls[0]["data"]["Body"]
    assert body == f"Deploy to prod?\n\nTap {delivery.callback_url} to reply."


async def test_deliver_parks_correlation_with_on_mismatch_and_wording(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # The Tier-2 deliver path copies the ask's digression policy and per-send wording onto the
    # parked correlation record, so the shared answer ladder reads the caller's refusal sentence
    # and policy when a typed reply is rejected.
    fake_httpx.responses.append(_accepted())

    await TwilioChannel().deliver(
        make_delivery(
            answer_format="text",
            on_mismatch=AnswerMismatchPolicy.BRIDGE,
            wording=Wording(answer=AnswerWording(rejected="Only yes or no, please. {reason}")),
        )
    )

    key = f"channel:twilio:pending:{correlation_key('+15550000001', '+15550000002')}"
    stored = Correlation.model_validate_json(fake_redis.store[key])
    assert stored.on_mismatch is AnswerMismatchPolicy.BRIDGE
    assert stored.wording is not None
    assert stored.wording.answer is not None
    assert stored.wording.answer.rejected == "Only yes or no, please. {reason}"


def test_channel_confirms_delivery_by_receipt():
    # A send returns once Twilio queued the message; its delivery arrives on the status webhook.
    assert TwilioChannel.confirms_delivery_by_receipt is True


def test_channel_advertises_media_only_and_no_other_capability():
    # MMS media is real, so media is advertised. SMS has no tappable buttons, native map
    # pin, template component model, or fillable form — so EVERY other capability flag is
    # absent. The platform guard reads these flags and refuses the matching shape (options,
    # sections, location, template, form) before it reaches this channel: honest reachability.
    assert TwilioChannel.supports_media_notifications is True
    for absent_flag in (
        "supports_interactive_notifications",
        "supports_location_notifications",
        "supports_template_notifications",
        "supports_form_notifications",
        "supports_form_delivery",
    ):
        assert getattr(TwilioChannel, absent_flag, False) is False, absent_flag


async def test_deliver_attaches_image_media_and_appends_links(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())
    media = [
        MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/a.png", caption="a diagram"),
        MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/b.png", caption=None),
        MediaItem(kind=MediaKind.LINK, url="https://docs.test/spec", caption="the spec"),
    ]
    await TwilioChannel().deliver(make_delivery(question="See attached.", media=media))

    data = fake_httpx.calls[0]["data"]
    # Each image is a MediaUrl (repeated field, a list on the wire).
    assert data["MediaUrl"] == ["https://cdn.test/a.png", "https://cdn.test/b.png"]
    # The link rides as an appended Body line.
    assert data["Body"] == "See attached.\nthe spec: https://docs.test/spec"


async def test_deliver_attaches_image_video_audio_as_media_urls_in_order(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # image/video/audio are renderable MMS bubbles: each rides as a MediaUrl, in order, and
    # their captions (alt-text a MediaUrl cannot carry) do NOT leak into the Body.
    fake_httpx.responses.append(_accepted())
    media = [
        MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/a.png", caption="a diagram"),
        MediaItem(kind=MediaKind.VIDEO, url="https://cdn.test/clip.mp4", caption="a demo clip"),
        MediaItem(kind=MediaKind.AUDIO, url="https://cdn.test/note.mp3", caption=None),
    ]
    await TwilioChannel().deliver(make_delivery(question="See attached.", media=media))

    data = fake_httpx.calls[0]["data"]
    assert data["MediaUrl"] == ["https://cdn.test/a.png", "https://cdn.test/clip.mp4", "https://cdn.test/note.mp3"]
    assert data["Body"] == "See attached."  # no caption lines for bubble media


async def test_deliver_renders_document_as_filename_body_line(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A document's suggested filename cannot ride a MediaUrl, so it degrades to a labelled
    # "filename: url" Body line (a named tappable link) — filename preferred over caption.
    fake_httpx.responses.append(_accepted())
    media = [MediaItem(kind=MediaKind.DOCUMENT, url="https://cdn.test/q3.pdf", filename="q3-report.pdf", caption="Q3")]
    await TwilioChannel().deliver(make_delivery(question="Here it is.", media=media))

    data = fake_httpx.calls[0]["data"]
    assert "MediaUrl" not in data  # a document is not an MMS attachment here
    assert data["Body"] == "Here it is.\nq3-report.pdf: https://cdn.test/q3.pdf"


async def test_deliver_document_without_filename_falls_back_to_caption_then_url(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    fake_httpx.responses.append(_accepted())
    media = [
        MediaItem(kind=MediaKind.DOCUMENT, url="https://cdn.test/a.pdf", caption="the spec"),
        MediaItem(kind=MediaKind.DOCUMENT, url="https://cdn.test/b.pdf"),
    ]
    await TwilioChannel().deliver(make_delivery(question="Docs.", media=media))

    data = fake_httpx.calls[0]["data"]
    assert data["Body"] == "Docs.\nthe spec: https://cdn.test/a.pdf\nhttps://cdn.test/b.pdf"


async def test_deliver_mixed_media_splits_bubbles_from_text_lines(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A mixed list: image+audio ride as MediaUrl (in order), while document+link ride as
    # Body lines (in order) — the two degradation lanes are independent and both faithful.
    fake_httpx.responses.append(_accepted())
    media = [
        MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/a.png", caption=None),
        MediaItem(kind=MediaKind.DOCUMENT, url="https://cdn.test/d.pdf", filename="deck.pdf"),
        MediaItem(kind=MediaKind.LINK, url="https://docs.test/spec", caption="the spec"),
        MediaItem(kind=MediaKind.AUDIO, url="https://cdn.test/n.mp3", caption=None),
    ]
    await TwilioChannel().deliver(make_delivery(question="Bundle.", media=media))

    data = fake_httpx.calls[0]["data"]
    assert data["MediaUrl"] == ["https://cdn.test/a.png", "https://cdn.test/n.mp3"]
    assert data["Body"] == "Bundle.\ndeck.pdf: https://cdn.test/d.pdf\nthe spec: https://docs.test/spec"


async def test_notify_attaches_video_audio_and_renders_document_line(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(queued_response(201, json={"sid": "SM_rich"}))
    media = [
        MediaItem(kind=MediaKind.VIDEO, url="https://cdn.test/clip.mp4", caption=None),
        MediaItem(kind=MediaKind.DOCUMENT, url="https://cdn.test/r.pdf", filename="report.pdf"),
    ]
    outcome = await TwilioChannel().notify(ChannelNotification(message="Update.", media=media))

    assert outcome.message_ids == ["SM_rich"]
    data = fake_httpx.calls[0]["data"]
    assert data["MediaUrl"] == ["https://cdn.test/clip.mp4"]
    assert data["Body"] == "Update.\nreport.pdf: https://cdn.test/r.pdf"


async def test_notify_document_only_renders_the_line_as_the_body(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A blank-message notification whose only content is a document renders the document line
    # AS the Body (no leading blank line), with no MediaUrl at all.
    fake_httpx.responses.append(queued_response(201, json={"sid": "SM_doconly"}))
    media = [MediaItem(kind=MediaKind.DOCUMENT, url="https://cdn.test/r.pdf", filename="report.pdf")]
    outcome = await TwilioChannel().notify(ChannelNotification(message="", media=media))

    assert outcome.message_ids == ["SM_doconly"]
    data = fake_httpx.calls[0]["data"]
    assert data["Body"] == "report.pdf: https://cdn.test/r.pdf"
    assert "MediaUrl" not in data


async def test_deliver_rejects_data_uri_image_before_reserve_or_send(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    media = [MediaItem(kind=MediaKind.IMAGE, url="data:image/png;base64,AAAA", caption=None)]
    with pytest.raises(ChannelInputError, match="data: image"):
        await TwilioChannel().deliver(make_delivery(media=media))
    # Refused up front: nothing reserved, nothing sent.
    assert not fake_httpx.calls
    assert not fake_redis.store


async def test_notify_attaches_image_media_and_appends_links(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(queued_response(201, json={"sid": "SM_media"}))
    media = [
        MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/x.png", caption=None),
        MediaItem(kind=MediaKind.LINK, url="https://docs.test/y", caption="doc"),
    ]
    outcome = await TwilioChannel().notify(ChannelNotification(message="Update.", media=media))

    assert outcome.message_ids == ["SM_media"]
    data = fake_httpx.calls[0]["data"]
    assert data["MediaUrl"] == ["https://cdn.test/x.png"]
    assert data["Body"] == "Update.\ndoc: https://docs.test/y"


async def test_notify_media_only_sends_a_body_less_mms(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A media-only notification (blank message, image only) sends a body-less MMS: the Body form
    # field is OMITTED entirely and only the MediaUrl rides — Twilio accepts that with media.
    fake_httpx.responses.append(queued_response(201, json={"sid": "SM_mediaonly"}))
    media = [MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/x.png", caption=None)]
    outcome = await TwilioChannel().notify(ChannelNotification(message="", media=media))

    assert outcome.message_ids == ["SM_mediaonly"]
    data = fake_httpx.calls[0]["data"]
    assert data["MediaUrl"] == ["https://cdn.test/x.png"]
    assert "Body" not in data  # no empty Body sent


async def test_notify_media_only_with_a_link_renders_the_link_as_the_body(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A media-only notification whose media carries a link renders that link AS the Body (no
    # leading blank line from the empty message), alongside any image MediaUrl.
    fake_httpx.responses.append(queued_response(201, json={"sid": "SM_link"}))
    media = [
        MediaItem(kind=MediaKind.LINK, url="https://docs.test/y", caption="doc"),
        MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/x.png", caption=None),
    ]
    outcome = await TwilioChannel().notify(ChannelNotification(message="", media=media))

    assert outcome.message_ids == ["SM_link"]
    data = fake_httpx.calls[0]["data"]
    assert data["Body"] == "doc: https://docs.test/y"
    assert data["MediaUrl"] == ["https://cdn.test/x.png"]


async def test_notify_rejects_data_uri_image_before_send(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    media = [MediaItem(kind=MediaKind.IMAGE, url="data:image/png;base64,AAAA", caption=None)]
    with pytest.raises(ChannelInputError, match="data: image"):
        await TwilioChannel().notify(ChannelNotification(message="hi", media=media))
    assert not fake_httpx.calls


async def test_reserve_precedes_send(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await TwilioChannel().deliver(make_delivery())

    kinds = [kind for kind, _ in fake_redis.events]
    assert kinds.index("redis_set") < kinds.index("http_post")


async def test_second_concurrent_question_rejected_loudly(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())
    await TwilioChannel().deliver(make_delivery())

    with pytest.raises(PendingReplyExistsError) as excinfo:
        await TwilioChannel().deliver(make_delivery(interaction_id="int-2"))

    assert isinstance(excinfo.value, ChannelDeliveryError)
    assert len(fake_httpx.calls) == 1  # no second send happened


async def test_send_rejection_raises_and_releases_reservation(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(queued_response(400, json={"code": 21211, "message": "Invalid 'To' number"}))

    with pytest.raises(ChannelDeliveryError, match=r"HTTP 400.*21211"):
        await TwilioChannel().deliver(make_delivery())

    # The pair was released — a follow-up deliver succeeds.
    fake_httpx.responses.append(_accepted())
    await TwilioChannel().deliver(make_delivery())


async def test_send_rejection_detail_bounded_for_non_json_body(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(queued_response(502, text="<html>" + "x" * 2000 + "</html>"))

    with pytest.raises(ChannelDeliveryError, match="HTTP 502") as excinfo:
        await TwilioChannel().deliver(make_delivery())

    assert len(str(excinfo.value)) < 600  # detail capped at 500 chars


async def test_send_rejection_surfaces_every_documented_field(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # The vendor's full error object is kept, in Twilio's documented field order, none
    # dropped: each present field a name=<render> token (repr for a scalar, compact
    # sorted JSON for a list/dict), joined by one space — the operator's diagnostic.
    body = {
        "code": 21211,
        "message": "The 'To' number is not a valid phone number.",
        "status": 400,
        "more_info": "https://www.twilio.com/docs/errors/21211",
    }
    fake_httpx.responses.append(queued_response(400, json=body))

    with pytest.raises(ChannelDeliveryError) as excinfo:
        await TwilioChannel().deliver(make_delivery())

    assert (
        "code=21211 message=\"The 'To' number is not a valid phone number.\" "
        "status=400 more_info='https://www.twilio.com/docs/errors/21211'"
    ) in str(excinfo.value)


async def test_send_rejection_simple_body_renders_only_present_fields(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A body carrying only code/message renders those two tokens and nothing else.
    fake_httpx.responses.append(queued_response(400, json={"code": 30001, "message": "Queue overflow"}))

    with pytest.raises(ChannelDeliveryError) as excinfo:
        await TwilioChannel().deliver(make_delivery())

    assert "code=30001 message='Queue overflow'" in str(excinfo.value)


async def test_transport_failure_raises_and_releases_reservation(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(httpx.ConnectError("boom"))

    with pytest.raises(ChannelDeliveryError, match="transport") as excinfo:
        await TwilioChannel().deliver(make_delivery())

    assert isinstance(excinfo.value.__cause__, httpx.ConnectError)
    fake_httpx.responses.append(_accepted())
    await TwilioChannel().deliver(make_delivery())


async def test_no_recipient_sends_to_default(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await TwilioChannel().deliver(make_delivery())

    assert fake_httpx.calls[0]["data"]["To"] == "+15550000002"  # the operator default


async def test_allowlisted_recipient_sends_and_correlates_to_it(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await TwilioChannel().deliver(make_delivery(recipient="+15550000003"))

    assert fake_httpx.calls[0]["data"]["To"] == "+15550000003"
    # The reservation is keyed per recipient — the pair uses the actual target.
    assert list(fake_redis.store) == ["channel:twilio:pending:+15550000001:+15550000003"]

    # A different pair stays free: the default-recipient ask still succeeds.
    fake_httpx.responses.append(_accepted())
    await TwilioChannel().deliver(make_delivery(interaction_id="int-2"))
    assert fake_httpx.calls[1]["data"]["To"] == "+15550000002"


async def test_unlisted_recipient_rejected_and_nothing_sent(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    with pytest.raises(ChannelDeliveryError, match="not on CHANNEL_TWILIO_ALLOWED_RECIPIENTS"):
        await TwilioChannel().deliver(make_delivery(recipient="+15559999999"))

    assert not fake_httpx.calls  # nothing sent
    assert not fake_redis.store  # nothing reserved
    assert not [event for event in fake_redis.events if event[0] == "redis_set"]


async def test_json_allowlist_padded_entry_matches_unpadded_recipient(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("CHANNEL_TWILIO_ALLOWED_RECIPIENTS", '[" +15550000003 ", ""]')
    reset_all_settings()

    fake_httpx.responses.append(_accepted())
    await TwilioChannel().deliver(make_delivery(recipient="+15550000003"))

    assert fake_httpx.calls[0]["data"]["To"] == "+15550000003"


async def test_empty_allowlist_rejects_any_requested_recipient(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_TWILIO_ALLOWED_RECIPIENTS")
    reset_all_settings()

    with pytest.raises(ChannelDeliveryError, match="not on CHANNEL_TWILIO_ALLOWED_RECIPIENTS"):
        await TwilioChannel().deliver(make_delivery(recipient="+15550000003"))

    assert not fake_httpx.calls
    assert not fake_redis.store


async def test_no_recipient_and_no_default_raises_delivery_error_before_any_work(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_TWILIO_DEFAULT_RECIPIENT")
    reset_all_settings()

    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_TWILIO_DEFAULT_RECIPIENT"):
        await TwilioChannel().deliver(make_delivery())

    assert not fake_redis.store  # nothing reserved
    assert not fake_httpx.calls  # nothing sent


async def test_deliver_missing_from_number_raises_delivery_error_before_any_work(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_TWILIO_FROM")
    reset_all_settings()

    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_TWILIO_FROM"):
        await TwilioChannel().deliver(make_delivery())

    assert not fake_httpx.calls  # nothing sent
    assert not fake_redis.store  # nothing reserved
    assert not fake_redis.events  # no HTTP call and no Redis write at all


async def test_deliver_missing_account_sid_raises_delivery_error_and_releases_reservation(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_TWILIO_ACCOUNT_SID")
    reset_all_settings()

    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_TWILIO_ACCOUNT_SID"):
        await TwilioChannel().deliver(make_delivery())

    assert not fake_httpx.calls  # checked before any network work — nothing sent
    assert not fake_redis.store  # the Tier-2 reservation was released, the pair is free


async def test_deliver_missing_auth_token_raises_delivery_error_and_releases_reservation(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_TWILIO_AUTH_TOKEN")
    reset_all_settings()

    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_TWILIO_AUTH_TOKEN"):
        await TwilioChannel().deliver(make_delivery())

    assert not fake_httpx.calls  # nothing sent
    assert not fake_redis.store  # the reservation was released


async def test_accepted_response_without_sid_raises(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(queued_response(201, json={"status": "queued"}))

    with pytest.raises(ChannelDeliveryError, match="no MessageSid"):
        await TwilioChannel().deliver(make_delivery())


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_tier1_link_send_skips_reservation(answer_format: str, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    delivery = make_delivery(answer_format=answer_format)
    await TwilioChannel().deliver(delivery)

    assert len(fake_httpx.calls) == 1
    body = fake_httpx.calls[0]["data"]["Body"]
    assert delivery.question in body
    assert delivery.callback_url in body  # plain tappable link
    assert not fake_redis.store  # no reservation, no correlation
    assert not [event for event in fake_redis.events if event[0] == "redis_set"]

    # The pair was never consumed: a follow-up typed-reply ask still succeeds.
    fake_httpx.responses.append(_accepted())
    await TwilioChannel().deliver(make_delivery(answer_format="text"))


async def test_notify_sends_plain_body_without_correlation(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await TwilioChannel().notify(ChannelNotification(message="Deploy finished."))

    assert len(fake_httpx.calls) == 1
    call = fake_httpx.calls[0]
    assert call["url"] == _MESSAGES_URL
    # No recipient requested — the operator default is the destination.
    assert call["data"] == {"To": "+15550000002", "From": "+15550000001", "Body": "Deploy finished."}
    assert call["auth"] == (_ACCOUNT_SID, "testtoken")
    # Fire-and-forget: no reservation, no Redis write of any kind.
    assert not fake_redis.store
    assert not [event for event in fake_redis.events if event[0] == "redis_set"]


async def test_notify_allowlisted_recipient_sends_to_it(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await TwilioChannel().notify(ChannelNotification(message="Heads up.", recipient="+15550000003"))

    assert fake_httpx.calls[0]["data"]["To"] == "+15550000003"
    assert not fake_redis.store


async def test_notify_unlisted_recipient_rejected_and_nothing_sent(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    with pytest.raises(ChannelDeliveryError, match="not on CHANNEL_TWILIO_ALLOWED_RECIPIENTS"):
        await TwilioChannel().notify(ChannelNotification(message="Heads up.", recipient="+15559999999"))

    assert not fake_httpx.calls  # nothing sent
    assert not fake_redis.store  # nothing reserved
    assert not fake_redis.events  # no HTTP call and no Redis write at all


async def test_notify_no_recipient_and_no_default_raises_delivery_error_before_any_work(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_TWILIO_DEFAULT_RECIPIENT")
    reset_all_settings()

    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_TWILIO_DEFAULT_RECIPIENT"):
        await TwilioChannel().notify(ChannelNotification(message="Heads up."))

    assert not fake_httpx.calls
    assert not fake_redis.store


async def test_notify_missing_from_number_raises_delivery_error_before_any_work(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_TWILIO_FROM")
    reset_all_settings()

    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_TWILIO_FROM"):
        await TwilioChannel().notify(ChannelNotification(message="Heads up."))

    assert not fake_httpx.calls  # nothing sent
    assert not fake_redis.store
    assert not fake_redis.events  # no HTTP call and no Redis write at all


async def test_notify_missing_auth_token_raises_delivery_error_and_nothing_sent(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_TWILIO_AUTH_TOKEN")
    reset_all_settings()

    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_TWILIO_AUTH_TOKEN"):
        await TwilioChannel().notify(ChannelNotification(message="Heads up."))

    assert not fake_httpx.calls  # checked before any network work — nothing sent
    assert not fake_redis.store  # notify never touches the correlation store
    assert not fake_redis.events


async def test_notify_returns_message_sid(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(queued_response(201, json={"sid": "SM_notify"}))

    outcome = await TwilioChannel().notify(ChannelNotification(message="Deploy finished."))

    assert outcome.message_ids == ["SM_notify"]


async def test_notify_sender_identity_sends_from_it_and_bypasses_whitelist(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # sender_identity present: send FROM it to the recipient VERBATIM, with the
    # recipient allowlist NOT consulted (the recipient is off the allowlist here).
    fake_httpx.responses.append(queued_response(201, json={"sid": "SM_bridge"}))

    outcome = await TwilioChannel().notify(
        ChannelNotification(message="Reply.", recipient="+15559999999", sender_identity="+15550000042")
    )

    assert outcome.message_ids == ["SM_bridge"]
    call = fake_httpx.calls[0]["data"]
    assert call["From"] == "+15550000042"  # sent from the routed identity, not CHANNEL_TWILIO_FROM
    assert call["To"] == "+15559999999"  # delivered to the initiator despite not being allowlisted
    assert not fake_redis.store  # fire-and-forget, no correlation


async def test_notify_no_sender_identity_uses_default_sender_and_enforces_whitelist(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # sender_identity absent: today's behavior — the configured CHANNEL_TWILIO_FROM
    # sends, and a caller-requested recipient must be on the allowlist.
    with pytest.raises(ChannelDeliveryError, match="not on CHANNEL_TWILIO_ALLOWED_RECIPIENTS"):
        await TwilioChannel().notify(ChannelNotification(message="Reply.", recipient="+15559999999"))
    assert not fake_httpx.calls

    fake_httpx.responses.append(queued_response(201, json={"sid": "SM_default"}))
    outcome = await TwilioChannel().notify(ChannelNotification(message="Reply.", recipient="+15550000003"))

    assert outcome.message_ids == ["SM_default"]
    assert fake_httpx.calls[0]["data"]["From"] == "+15550000001"  # CHANNEL_TWILIO_FROM
    assert fake_httpx.calls[0]["data"]["To"] == "+15550000003"


async def test_notify_two_sender_identities_each_send_from_their_own_number(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # one account, many numbers — each sender_identity replies from its own number.
    fake_httpx.responses.append(queued_response(201, json={"sid": "SM_a"}))
    fake_httpx.responses.append(queued_response(201, json={"sid": "SM_b"}))

    await TwilioChannel().notify(
        ChannelNotification(message="From A.", recipient="+15551110000", sender_identity="+15550000010")
    )
    await TwilioChannel().notify(
        ChannelNotification(message="From B.", recipient="+15552220000", sender_identity="+15550000020")
    )

    assert fake_httpx.calls[0]["data"]["From"] == "+15550000010"
    assert fake_httpx.calls[0]["data"]["To"] == "+15551110000"
    assert fake_httpx.calls[1]["data"]["From"] == "+15550000020"
    assert fake_httpx.calls[1]["data"]["To"] == "+15552220000"


async def test_notify_sender_identity_falls_back_to_default_recipient_when_none_requested(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # sender_identity set but no recipient: the operator default is the destination.
    fake_httpx.responses.append(queued_response(201, json={"sid": "SM_def"}))

    outcome = await TwilioChannel().notify(ChannelNotification(message="Reply.", sender_identity="+15550000042"))

    assert outcome.message_ids == ["SM_def"]
    assert fake_httpx.calls[0]["data"]["From"] == "+15550000042"
    assert fake_httpx.calls[0]["data"]["To"] == "+15550000002"  # CHANNEL_TWILIO_DEFAULT_RECIPIENT


async def test_notify_sender_identity_and_no_default_raises_before_any_work(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_TWILIO_DEFAULT_RECIPIENT")
    reset_all_settings()

    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_TWILIO_DEFAULT_RECIPIENT"):
        await TwilioChannel().notify(ChannelNotification(message="Reply.", sender_identity="+15550000042"))

    assert not fake_httpx.calls


async def test_notify_twilio_rejection_raises_delivery_error(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # The WhatsApp 24-hour-window rejection (error 63016) is one such response:
    # a freeform Body outside the window surfaces as this loud error.
    fake_httpx.responses.append(queued_response(400, json={"code": 63016, "message": "Outside the allowed window"}))

    with pytest.raises(ChannelDeliveryError, match=r"HTTP 400.*63016"):
        await TwilioChannel().notify(ChannelNotification(message="Heads up.", recipient="whatsapp:+15550000004"))

    assert not fake_redis.store  # still nothing reserved on failure


# --- settle: a delivered question ended -------------------------------------


def _pair_holder(fake_redis: FakeRedis, human: str) -> str | None:
    raw = fake_redis.store.get(f"channel:twilio:pending:{correlation_key('+15550000001', human)}")
    return None if raw is None else Correlation.model_validate_json(raw).interaction_id


@pytest.mark.parametrize("end", ["answered", "withdrawn"])
async def test_settle_frees_the_pair_so_a_second_ask_is_accepted(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, end: str
):
    from tai42_contract.channels import ChannelSettlement

    channel = TwilioChannel()
    fake_httpx.responses.append(_accepted())
    await channel.deliver(make_delivery(interaction_id="int-A", recipient="+15550000003"))
    with pytest.raises(PendingReplyExistsError):
        await channel.deliver(make_delivery(interaction_id="int-B", recipient="+15550000003"))

    await channel.settle(
        ChannelSettlement(
            interaction_id="int-A",
            recipient="+15550000003",
            timeout_at=_DEADLINE,
            end=end,  # type: ignore[arg-type]
        )
    )

    fake_httpx.responses.append(_accepted())
    await channel.deliver(make_delivery(interaction_id="int-B", recipient="+15550000003"))
    assert _pair_holder(fake_redis, "+15550000003") == "int-B"


async def test_settle_never_drops_another_asks_reservation(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    from tai42_contract.channels import ChannelSettlement

    fake_httpx.responses.append(_accepted())
    await TwilioChannel().deliver(make_delivery(interaction_id="int-A", recipient="+15550000003"))

    await TwilioChannel().settle(
        ChannelSettlement(interaction_id="int-X", recipient="+15550000003", timeout_at=_DEADLINE, end="withdrawn")
    )

    assert _pair_holder(fake_redis, "+15550000003") == "int-A"


async def test_settle_is_a_no_op_when_nothing_is_pending(fake_redis: FakeRedis):
    from tai42_contract.channels import ChannelSettlement

    await TwilioChannel().settle(
        ChannelSettlement(interaction_id="int-A", recipient="+15550000003", timeout_at=_DEADLINE, end="withdrawn")
    )
    await TwilioChannel().settle(
        ChannelSettlement(interaction_id="int-A", recipient="+15550000003", timeout_at=_DEADLINE, end="withdrawn")
    )

    assert fake_redis.store == {}


async def test_settle_with_no_recipient_releases_the_default_recipients_hold(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    from tai42_contract.channels import ChannelSettlement

    # An ask with no recipient is delivered to (and held for) the operator's default recipient.
    fake_httpx.responses.append(_accepted())
    await TwilioChannel().deliver(make_delivery(interaction_id="int-A"))
    assert _pair_holder(fake_redis, "+15550000002") == "int-A"

    await TwilioChannel().settle(ChannelSettlement(interaction_id="int-A", timeout_at=_DEADLINE, end="withdrawn"))

    assert _pair_holder(fake_redis, "+15550000002") is None


async def test_settle_of_a_recipient_no_longer_allowlisted_still_releases(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_contract.channels import ChannelSettlement
    from tai42_kit.settings import reset_all_settings

    fake_httpx.responses.append(_accepted())
    await TwilioChannel().deliver(make_delivery(interaction_id="int-A", recipient="+15550000003"))
    # The operator removes the address from the allowlist after the ask went out.
    monkeypatch.setenv("CHANNEL_TWILIO_ALLOWED_RECIPIENTS", "whatsapp:+15550000004")
    reset_all_settings()

    await TwilioChannel().settle(
        ChannelSettlement(interaction_id="int-A", recipient="+15550000003", timeout_at=_DEADLINE, end="withdrawn")
    )

    assert _pair_holder(fake_redis, "+15550000003") is None


async def test_settle_store_fault_raises_a_retryable_delivery_error(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    from redis.exceptions import ConnectionError as RedisConnectionError
    from tai42_contract.channels import ChannelSettlement

    async def _down(*_args: object, **_kwargs: object) -> int:
        raise RedisConnectionError("connection refused")

    monkeypatch.setattr(fake_redis, "eval", _down)

    with pytest.raises(ChannelDeliveryError) as excinfo:
        await TwilioChannel().settle(
            ChannelSettlement(interaction_id="int-A", recipient="+15550000003", timeout_at=_DEADLINE, end="withdrawn")
        )
    assert excinfo.value.retryable is True
