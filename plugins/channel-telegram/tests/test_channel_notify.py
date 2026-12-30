"""Telegram interactive notifications: plain/option/link/section rendering,
callback-data minting, media and location sends, and the working signal.
"""

from __future__ import annotations

import json

import httpx
import pytest
from tai42_contract.channels import (
    ChannelDeliveryError,
    ChannelInputError,
    ChannelNotification,
    LinkOption,
    Option,
    OptionSection,
    ReplyOption,
)
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, StoredMedia
from tai42_contract.interactions.models import LocationElement, MediaItem, MediaKind
from tai42_kit.settings import reset_all_settings

from tai42_channel_telegram.channel import TelegramChannel

from .conftest import _TOKEN, BOT_ID, CONNECTION_ID, StubConnectors, _records, multipart_parts, sent_methods

_MEDIA_ID = "m" * 43
_SERVED_URL = f"https://example.test{MEDIA_ROUTE_PREFIX}{_MEDIA_ID}"


async def test_notify_sends_plain_payload_to_default_without_correlation(http_recorder, fake_redis):
    await TelegramChannel().notify(ChannelNotification(message="Deploy finished."))

    assert len(http_recorder.requests) == 1
    request = http_recorder.requests[0]
    assert str(request.url) == f"https://api.telegram.org/bot{_TOKEN}/sendMessage"
    # Exactly chat_id + text: no reply_markup, no force_reply, no url button.
    assert json.loads(request.content) == {"chat_id": "777", "text": "Deploy finished."}
    # Fire-and-forget: nothing is written to the correlation store.
    assert fake_redis.store == {}
    assert fake_redis.ttls == {}


async def test_notify_caller_recipient_on_allowlist_sends_to_it(http_recorder, fake_redis):
    await TelegramChannel().notify(ChannelNotification(message="ping", recipient="888"))

    assert len(http_recorder.requests) == 1
    assert json.loads(http_recorder.requests[0].content) == {"chat_id": "888", "text": "ping"}
    assert fake_redis.store == {}


async def test_notify_with_no_default_connection_names_the_setting_before_any_other_check(
    http_recorder, fake_redis, monkeypatch: pytest.MonkeyPatch
):
    # The notification also names an unlisted recipient — the connection is
    # read first, so the config error is the one that raises.
    monkeypatch.delenv("CHANNEL_TELEGRAM_DEFAULT_CONNECTION")
    reset_all_settings()
    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_TELEGRAM_DEFAULT_CONNECTION"):
        await TelegramChannel().notify(ChannelNotification(message="ping", recipient="666"))
    assert http_recorder.requests == []


async def test_notify_caller_recipient_not_on_allowlist_refuses_without_sending(http_recorder, fake_redis):
    with pytest.raises(ChannelDeliveryError, match="not on CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS"):
        await TelegramChannel().notify(ChannelNotification(message="ping", recipient="666"))
    assert http_recorder.requests == []
    assert fake_redis.store == {}


@pytest.mark.parametrize(
    ("responder", "match"),
    [
        pytest.param(
            lambda request: httpx.Response(
                429,
                json={
                    "ok": False,
                    "error_code": 429,
                    "description": "Too Many Requests",
                    "parameters": {"retry_after": 5},
                },
            ),
            "error_code=429",
            id="non-200-json-error",
        ),
        pytest.param(lambda request: httpx.Response(500, text="server error"), "rejected", id="non-200-non-json"),
        pytest.param(
            lambda request: httpx.Response(200, text="not json"), "body that is not a JSON object", id="non-json"
        ),
        pytest.param(
            lambda request: httpx.Response(200, json={"ok": False, "error_code": 403, "description": "Forbidden"}),
            "error_code=403",
            id="ok-false",
        ),
    ],
)
async def test_notify_failure_response_raises_token_free(http_recorder, fake_redis, responder, match: str):
    http_recorder.responder = responder
    with pytest.raises(ChannelDeliveryError, match=match) as excinfo:
        await TelegramChannel().notify(ChannelNotification(message="ping"))
    assert "notification" in str(excinfo.value)
    assert _TOKEN not in str(excinfo.value)
    assert fake_redis.store == {}


async def test_notify_returns_sent_message_id(http_recorder, fake_redis):
    # The default responder mints message_id 42; notify returns it as [str].
    result = await TelegramChannel().notify(ChannelNotification(message="Deploy finished."))
    assert result.message_ids == ["42"]


async def test_notify_ok_without_message_id_raises(http_recorder, fake_redis):
    http_recorder.responder = lambda request: httpx.Response(200, json={"ok": True, "result": {}})
    with pytest.raises(ChannelDeliveryError, match=r"carried no result\.message_id") as excinfo:
        await TelegramChannel().notify(ChannelNotification(message="ping"))
    assert "notification" in str(excinfo.value)


async def test_notify_sender_identity_matches_sends_verbatim_and_returns_id(http_recorder, fake_redis):
    # sender_identity = this bot's numeric id -> send to the given recipient
    # verbatim (allowlist bypassed for the bridge reply), returning the message id.
    result = await TelegramChannel().notify(
        ChannelNotification(message="reply", recipient="555", sender_identity="123456")
    )
    assert result.message_ids == ["42"]
    assert json.loads(http_recorder.requests[0].content) == {"chat_id": "555", "text": "reply"}


async def test_notify_under_an_identity_no_connection_holds_sends_nothing(http_recorder, fake_redis):
    with pytest.raises(ChannelDeliveryError, match="no connected Telegram bot has the id 999999"):
        await TelegramChannel().notify(ChannelNotification(message="reply", recipient="555", sender_identity="999999"))
    assert http_recorder.requests == []


def test_channel_advertises_media_and_interactive_notifications():
    # The central notify guard reads these before handing a media / options
    # notification to this channel.
    assert TelegramChannel.supports_media_notifications is True
    assert TelegramChannel.supports_interactive_notifications is True


async def test_notify_sends_body_then_photos_returning_every_id(http_recorder, fake_redis, media_fetch):
    # The body (with link items appended) goes first as one sendMessage, then each
    # image item as its own sendPhoto; every minted message id is returned in order.
    media = [
        MediaItem(kind=MediaKind.LINK, url="https://docs.test/x", caption="doc"),
        MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/a.png", caption="pic a"),
        MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/b.png", caption=None),
    ]
    result = await TelegramChannel().notify(ChannelNotification(message="See below.", media=media))

    methods = sent_methods(http_recorder.requests)
    assert methods == ["sendMessage", "sendPhoto", "sendPhoto"]
    body = json.loads(http_recorder.requests[0].content)
    assert body["text"] == "See below.\ndoc: https://docs.test/x"
    assert "reply_markup" not in body  # no options -> no keyboard
    first, second = (multipart_parts(request) for request in http_recorder.requests[1:])
    assert first["photo"].content == b"png-bytes"
    assert first["caption"].content == b"pic a"
    # A captionless image sends no caption field.
    assert set(second) == {"chat_id", "photo"}
    assert result.message_ids == ["42", "42", "42"]
    # Fire-and-forget: no correlation is stored (no options here).
    assert fake_redis.store == {}


async def test_notify_media_only_images_skip_the_sendmessage(http_recorder, fake_redis, media_fetch):
    # A media-only notification (blank message, images only) sends NO text sendMessage — just a
    # sendPhoto per image. Telegram rejects an empty text, so the message is skipped entirely.
    media = [
        MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/a.png", caption="pic a"),
        MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/b.png", caption=None),
    ]
    result = await TelegramChannel().notify(ChannelNotification(message="", media=media))

    methods = sent_methods(http_recorder.requests)
    assert methods == ["sendPhoto", "sendPhoto"]  # no sendMessage
    assert result.message_ids == ["42", "42"]


async def test_notify_media_only_with_a_link_renders_the_link_as_the_body(http_recorder, fake_redis, media_fetch):
    # A media-only notification whose media carries a link renders that link AS the sendMessage
    # text (no leading blank line from the empty message), then the image sendPhoto(s).
    media = [
        MediaItem(kind=MediaKind.LINK, url="https://docs.test/x", caption="doc"),
        MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/a.png", caption=None),
    ]
    result = await TelegramChannel().notify(ChannelNotification(message="", media=media))

    methods = sent_methods(http_recorder.requests)
    assert methods == ["sendMessage", "sendPhoto"]
    body = json.loads(http_recorder.requests[0].content)
    assert body["text"] == "doc: https://docs.test/x"
    assert result.message_ids == ["42", "42"]


async def test_notify_options_render_keyboard_and_store_side_record(http_recorder, fake_redis):
    # Notify reply options render as an inline keyboard on the body message; the option
    # records are kept in a side record (keyed by the anchor message id) so a later tap
    # bridges the option text, with the operator-set notify TTL.
    options: list[Option] = [ReplyOption(text="a"), ReplyOption(text="b"), ReplyOption(text="c")]
    result = await TelegramChannel().notify(ChannelNotification(message="Pick one:", options=options))

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {
        "inline_keyboard": [
            [{"text": "a", "callback_data": "0"}],
            [{"text": "b", "callback_data": "1"}],
            [{"text": "c", "callback_data": "2"}],
        ]
    }
    assert result.message_ids == ["42"]
    # No author-set ids: the wire token is the index, id/description null.
    assert json.loads(fake_redis.store["channel:telegram:opts:123456:777:42"]) == _records(
        ("0", "a", None, None), ("1", "b", None, None), ("2", "c", None, None)
    )
    assert fake_redis.ttls["channel:telegram:opts:123456:777:42"] == 86_400  # the default option-tap TTL
    # No correlation record — a notify has no callback/ask.
    assert "channel:telegram:corr:123456:777:42" not in fake_redis.store


async def test_notify_options_stay_tappable_for_the_bots_own_time(
    http_recorder, fake_redis, connectors: StubConnectors
):
    connectors.connect(BOT_ID, _TOKEN, CONNECTION_ID, settings={"option_tap_ttl_seconds": 60})
    await TelegramChannel().notify(ChannelNotification(message="Pick one:", options=[ReplyOption(text="a")]))
    assert fake_redis.ttls["channel:telegram:opts:123456:777:42"] == 60


async def test_notify_reply_option_authored_id_rides_callback_data_and_side_record(http_recorder, fake_redis):
    # An author-set id on a reply option rides verbatim on the wire as callback_data (within
    # Telegram's 64-byte cap) so a tap echoes it back, and is kept in the side record so a
    # bridged tap surfaces it as params.reply_id. A description rides the record too.
    options: list[Option] = [
        ReplyOption(text="Yes", id="yes-1", description="the affirmative"),
        ReplyOption(text="No"),
    ]
    await TelegramChannel().notify(ChannelNotification(message="Pick one:", options=options))

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {
        "inline_keyboard": [
            [{"text": "Yes", "callback_data": "yes-1"}],  # the author-set id, verbatim
            [{"text": "No", "callback_data": "1"}],  # minted index (no author id)
        ]
    }
    assert json.loads(fake_redis.store["channel:telegram:opts:123456:777:42"]) == _records(
        ("yes-1", "Yes", "yes-1", "the affirmative"), ("1", "No", None, None)
    )


async def test_notify_link_option_renders_native_url_button_no_record(http_recorder, fake_redis):
    # A link option renders as a native inline url button (a tap opens the url, no message)
    # and keeps no side record; a reply option beside it still gets a callback button + record.
    options: list[Option] = [
        ReplyOption(text="Chat", id="chat"),
        LinkOption(label="Docs", url="https://docs.test/x"),
    ]
    await TelegramChannel().notify(ChannelNotification(message="Pick one:", options=options))

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {
        "inline_keyboard": [
            [{"text": "Chat", "callback_data": "chat"}],
            [{"text": "Docs", "url": "https://docs.test/x"}],
        ]
    }
    # Only the reply option is kept as a record; the link button carries no callback.
    assert json.loads(fake_redis.store["channel:telegram:opts:123456:777:42"]) == _records(
        ("chat", "Chat", "chat", None)
    )


async def test_notify_long_authored_id_falls_back_to_minted_index(http_recorder, fake_redis):
    # An author-set id past Telegram's 64-byte callback_data cap cannot ride the wire; the
    # button gets a minted index token, but the record STILL keeps the id so a tap surfaces
    # params.reply_id.
    long_id = "x" * 100
    options: list[Option] = [ReplyOption(text="Yes", id=long_id)]
    await TelegramChannel().notify(ChannelNotification(message="Pick one:", options=options))

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "Yes", "callback_data": "0"}]]}
    assert json.loads(fake_redis.store["channel:telegram:opts:123456:777:42"]) == _records(("0", "Yes", long_id, None))


async def test_notify_sections_group_rows_and_render_titles_in_text(http_recorder, fake_redis):
    # Telegram has no native sections: the section titles render as text header lines on the
    # body, and the rows across every section render as callback buttons grouped in order.
    sections = [
        OptionSection(title="Fruit", rows=[ReplyOption(text="Apple", id="a"), ReplyOption(text="Pear")]),
        OptionSection(title="Veg", rows=[ReplyOption(text="Kale")]),
    ]
    await TelegramChannel().notify(ChannelNotification(message="Choose:", sections=sections))

    body = json.loads(http_recorder.requests[0].content)
    assert body["text"] == "Choose:\nFruit\nVeg"  # message then section titles
    assert "parse_mode" not in body  # no footer -> plain text
    assert body["reply_markup"] == {
        "inline_keyboard": [
            [{"text": "Apple", "callback_data": "a"}],
            [{"text": "Pear", "callback_data": "1"}],
            [{"text": "Kale", "callback_data": "2"}],
        ]
    }
    assert json.loads(fake_redis.store["channel:telegram:opts:123456:777:42"]) == _records(
        ("a", "Apple", "a", None), ("1", "Pear", None, None), ("2", "Kale", None, None)
    )


async def test_notify_footer_renders_as_trailing_italic_line(http_recorder, fake_redis):
    # A footer renders as a trailing muted italic line; a footer needs inline formatting, so
    # the whole body is HTML-escaped and sent with parse_mode=HTML.
    options: list[Option] = [ReplyOption(text="Go")]
    await TelegramChannel().notify(ChannelNotification(message="Ready? <ok>", options=options, footer="expires soon"))

    body = json.loads(http_recorder.requests[0].content)
    assert body["parse_mode"] == "HTML"
    assert body["text"] == "Ready? &lt;ok&gt;\n<i>expires soon</i>"


async def test_notify_header_media_carries_body_as_caption_with_keyboard(http_recorder, fake_redis, media_fetch):
    # A media header rides the standard composition: the media is sent WITH the body as its
    # caption and the keyboard attached, one message, when the body fits the caption cap.
    header = MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/h.png")
    options: list[Option] = [ReplyOption(text="Go", id="go")]
    result = await TelegramChannel().notify(ChannelNotification(message="Look:", options=options, header=header))

    methods = sent_methods(http_recorder.requests)
    assert methods == ["sendPhoto"]  # one composed message
    parts = multipart_parts(http_recorder.requests[0])
    assert set(parts) == {"chat_id", "photo", "caption", "reply_markup"}
    assert parts["photo"].content == b"png-bytes"
    assert parts["caption"].content == b"Look:"
    assert json.loads(parts["reply_markup"].content) == {"inline_keyboard": [[{"text": "Go", "callback_data": "go"}]]}
    assert result.message_ids == ["42"]
    # The keyboard-carrying (caption) message anchors the option side record.
    assert json.loads(fake_redis.store["channel:telegram:opts:123456:777:42"]) == _records(("go", "Go", "go", None))


def test_mint_callback_data_hash_fallback_on_index_collision():
    # An author-set id numerically equal to another button's index forces the minted
    # token onto the deterministic hash path, keeping every token in the keyboard unique.
    from tai42_channel_telegram.compose import _mint_callback_data

    used = {"1"}  # button 0 authored id "1" already claimed the index-1 token
    token = _mint_callback_data(None, 1, used)
    assert token.startswith("h")
    assert len(token) == 17
    assert token not in used


async def test_notify_header_caption_cap_counts_utf16_units(http_recorder, fake_redis, media_fetch):
    # Telegram caps captions at 1024 UTF-16 code units, not code points: emoji count
    # double. A 600-emoji body (600 code points, 1200 UTF-16 units) must take the
    # SPLIT path (media alone, then text+keyboard), never the caption path.
    header = MediaItem(kind=MediaKind.VIDEO, url="https://cdn.test/h.mp4")
    options: list[Option] = [ReplyOption(text="Go", id="go")]
    body = "\U0001f389" * 600
    await TelegramChannel().notify(ChannelNotification(message=body, options=options, header=header))

    methods = sent_methods(http_recorder.requests)
    assert methods == ["sendVideo", "sendMessage"]
    assert "caption" not in multipart_parts(http_recorder.requests[0])


async def test_notify_header_media_degrades_to_separate_message_when_body_too_long(
    http_recorder, fake_redis, media_fetch
):
    # A body past Telegram's caption cap cannot ride as a caption: the header media is sent
    # alone, then the text-plus-keyboard message (which anchors the option record).
    header = MediaItem(kind=MediaKind.VIDEO, url="https://cdn.test/h.mp4")
    options: list[Option] = [ReplyOption(text="Go", id="go")]
    long_message = "m" * 1025  # over the 1024-char caption cap
    result = await TelegramChannel().notify(ChannelNotification(message=long_message, options=options, header=header))

    methods = sent_methods(http_recorder.requests)
    assert methods == ["sendVideo", "sendMessage"]
    assert set(multipart_parts(http_recorder.requests[0])) == {"chat_id", "video"}  # no caption
    text_body = json.loads(http_recorder.requests[1].content)
    assert text_body["text"] == long_message
    assert text_body["reply_markup"] == {"inline_keyboard": [[{"text": "Go", "callback_data": "go"}]]}
    assert result.message_ids == ["42", "42"]


async def test_notify_document_video_audio_send_by_kind(http_recorder, fake_redis, media_fetch):
    # A document/video/audio media item is sent via its matching Bot API method (caption
    # included when set), not only images.
    media = [
        MediaItem(kind=MediaKind.DOCUMENT, url="https://cdn.test/a.pdf", caption="the report", filename="report.pdf"),
        MediaItem(kind=MediaKind.VIDEO, url="https://cdn.test/b.mp4", caption=None),
        MediaItem(kind=MediaKind.AUDIO, url="https://cdn.test/c.mp3", caption="a clip"),
    ]
    result = await TelegramChannel().notify(ChannelNotification(message="Files:", media=media))

    methods = sent_methods(http_recorder.requests)
    assert methods == ["sendMessage", "sendDocument", "sendVideo", "sendAudio"]
    document, video, audio = (multipart_parts(request) for request in http_recorder.requests[1:])
    assert document["document"].filename == "report.pdf"
    assert document["caption"].content == b"the report"
    assert set(video) == {"chat_id", "video"}
    assert audio["audio"].filename == "c.mp3"
    assert audio["caption"].content == b"a clip"
    assert result.message_ids == ["42", "42", "42", "42"]


async def test_notify_location_sends_send_location(http_recorder, fake_redis):
    # A bare location (no name+address) is a sendLocation pin.
    location = LocationElement(latitude=51.5, longitude=-0.12)
    result = await TelegramChannel().notify(ChannelNotification(message="Here:", location=location))

    methods = sent_methods(http_recorder.requests)
    assert methods == ["sendMessage", "sendLocation"]
    assert json.loads(http_recorder.requests[1].content) == {"chat_id": "777", "latitude": 51.5, "longitude": -0.12}
    assert result.message_ids == ["42", "42"]


async def test_notify_location_with_name_and_address_sends_venue(http_recorder, fake_redis):
    # A location carrying BOTH a name and an address is a sendVenue (Telegram's venue send
    # requires a title AND an address).
    location = LocationElement(latitude=51.5, longitude=-0.12, name="The Office", address="1 High St")
    await TelegramChannel().notify(ChannelNotification(message="", location=location))

    methods = sent_methods(http_recorder.requests)
    assert methods == ["sendVenue"]  # blank message -> no sendMessage
    assert json.loads(http_recorder.requests[0].content) == {
        "chat_id": "777",
        "latitude": 51.5,
        "longitude": -0.12,
        "title": "The Office",
        "address": "1 High St",
    }


async def test_notify_data_uri_image_is_refused_before_any_send(http_recorder, fake_redis):
    media = [MediaItem(kind=MediaKind.IMAGE, url="data:image/png;base64,AAAA", caption=None)]
    with pytest.raises(ChannelInputError, match="data: image"):
        await TelegramChannel().notify(ChannelNotification(message="hi", media=media))
    assert http_recorder.requests == []


async def test_notify_photo_failure_after_body_names_delivered_ids(http_recorder, fake_redis, media_fetch):
    # A photo that fails mid-send raises naming the ids already delivered (the body),
    # so a partial multi-part send stays visible.
    def responder(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/sendPhoto"):
            return httpx.Response(200, json={"ok": False, "error_code": 400, "description": "bad photo"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42, "chat": {"id": 777}}})

    http_recorder.responder = responder
    media = [MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/a.png", caption=None)]
    with pytest.raises(ChannelDeliveryError, match=r"after delivering \['42'\]"):
        await TelegramChannel().notify(ChannelNotification(message="hi", media=media))


def test_working_signal_expiry_seconds_is_the_chat_action_lifetime():
    # The refresh loop reads this ClassVar to know how often to re-send the typing action.
    assert TelegramChannel.working_signal_expiry_seconds == 5.0


async def test_signal_working_active_sends_one_typing_chat_action(http_recorder, fake_redis):
    await TelegramChannel().signal_working(recipient="777")
    assert len(http_recorder.requests) == 1
    request = http_recorder.requests[0]
    assert request.method == "POST"
    assert str(request.url) == f"https://api.telegram.org/bot{_TOKEN}/sendChatAction"
    assert json.loads(request.content) == {"chat_id": 777, "action": "typing"}


async def test_signal_working_inactive_is_a_no_op(http_recorder, fake_redis):
    # Telegram's chat action self-expires and the Bot API has no stop call, so a clear
    # sends nothing.
    await TelegramChannel().signal_working(recipient="777", active=False)
    assert http_recorder.requests == []


async def test_signal_working_raises_channel_delivery_error_on_rejection(http_recorder, fake_redis):
    # A vendor rejection surfaces as ChannelDeliveryError; the loop logs and counts it.
    http_recorder.responder = lambda request: httpx.Response(200, json={"ok": False, "description": "no"})
    with pytest.raises(ChannelDeliveryError, match="sendChatAction rejected"):
        await TelegramChannel().signal_working(recipient="777")


@pytest.mark.parametrize(
    ("filename", "mime"),
    [
        ("terms.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        ("figures.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("rows.csv", "text/csv"),
    ],
)
async def test_an_office_document_arrives_by_upload_under_its_name(
    http_recorder, fake_redis, media, filename: str, mime: str
):
    media.stored[_MEDIA_ID] = StoredMedia(mime=mime, data=b"file-bytes")
    item = MediaItem(kind=MediaKind.DOCUMENT, url=_SERVED_URL, caption="as asked", filename=filename)

    await TelegramChannel().notify(ChannelNotification(message="Here it is.", media=[item]))

    assert sent_methods(http_recorder.requests) == ["sendMessage", "sendDocument"]
    parts = multipart_parts(http_recorder.requests[1])
    assert parts["document"] == (filename, mime, b"file-bytes")
    assert parts["chat_id"].content == b"777"
    assert parts["caption"].content == b"as asked"


@pytest.mark.parametrize(
    "location",
    [
        LocationElement(latitude=51.5, longitude=-0.12, name="The Office"),
        LocationElement(latitude=51.5, longitude=-0.12, address="The Office"),
    ],
    ids=["name", "address"],
)
async def test_a_place_with_one_label_sends_the_pin_then_the_label(http_recorder, fake_redis, location):
    result = await TelegramChannel().notify(ChannelNotification(message="", location=location))

    assert sent_methods(http_recorder.requests) == ["sendLocation", "sendMessage"]
    pin, label = (json.loads(request.content) for request in http_recorder.requests)
    assert pin == {"chat_id": "777", "latitude": 51.5, "longitude": -0.12}
    assert label == {"chat_id": "777", "text": "The Office"}
    assert result.message_ids == ["42", "42"]


async def test_a_data_uri_header_is_refused_before_any_send(http_recorder, fake_redis):
    header = MediaItem(kind=MediaKind.IMAGE, url="data:image/png;base64,AAAA")
    options: list[Option] = [ReplyOption(text="Go")]
    with pytest.raises(ChannelInputError, match="data: image"):
        await TelegramChannel().notify(ChannelNotification(message="Look:", options=options, header=header))
    assert http_recorder.requests == []


async def test_a_file_that_cannot_be_read_stops_the_send_there(http_recorder, fake_redis, media):
    media.stored[_MEDIA_ID] = StoredMedia(mime="text/csv", data=b"a,b")
    gone = MediaItem(kind=MediaKind.DOCUMENT, url=f"https://example.test{MEDIA_ROUTE_PREFIX}{'z' * 43}")
    held = MediaItem(kind=MediaKind.DOCUMENT, url=_SERVED_URL)

    with pytest.raises(ChannelDeliveryError, match=r"after delivering \['42'\]"):
        await TelegramChannel().notify(ChannelNotification(message="hi", media=[gone, held]))

    assert sent_methods(http_recorder.requests) == ["sendMessage"]


async def test_the_working_signal_goes_out_as_the_conversations_bot(http_recorder, fake_redis, connectors):
    connectors.connect("222", "222:other-token", "0b7e4b5e-1111-4a6b-9c55-000000000002")
    await TelegramChannel().signal_working(recipient="777", sender_identity="222")
    assert str(http_recorder.requests[0].url) == "https://api.telegram.org/bot222:other-token/sendChatAction"
