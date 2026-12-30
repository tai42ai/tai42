"""Telegram channel delivery: ask/select/media/form sends, correlation storage,
error surfacing, and recipient scoping and allowlisting.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from tai42_contract.channels import (
    ChannelDelivery,
    ChannelDeliveryError,
    ChannelNotification,
    Correlation,
    Option,
    ReplyOption,
)
from tai42_contract.interactions.models import (
    AnswerMismatchPolicy,
    AnswerWording,
    ChoiceWording,
    FormWording,
    LineWording,
    MediaItem,
    MediaKind,
    Wording,
)
from tai42_kit.settings import reset_all_settings

from tai42_channel_telegram.channel import TelegramChannel
from tai42_channel_telegram.compose import _deadline_line, _question_text

from .conftest import _TOKEN, _records, multipart_parts, sent_methods

_CALLBACK = "https://example.test/api/interactions/callback/tkt"


def _stored_correlation(fake_redis, key: str = "channel:telegram:corr:123456:777:42") -> Correlation:
    """The :class:`Correlation` the store persisted under ``key`` (a JSON record now,
    carrying callback_url + interaction_id + ttl_deadline). The key is chat-scoped:
    ``channel:telegram:corr:{bot_id}:{chat_id}:{message_id}`` — the default target chat is 777."""
    return Correlation.model_validate_json(fake_redis.store[key])


def _delivery(
    answer_format: str = "text",
    options: list[str] | None = None,
    timeout_in: float = 600,
    recipient: str | None = None,
    schema: dict | None = None,
    data: Any = None,
    pages: Any = None,
    reactions: Any = None,
    wording: Wording | None = None,
    on_mismatch: AnswerMismatchPolicy | None = None,
) -> ChannelDelivery:
    extra: dict[str, Any] = {} if on_mismatch is None else {"on_mismatch": on_mismatch}
    return ChannelDelivery(
        interaction_id="int-1",
        question="Which one?",
        answer_format=answer_format,
        options=options,
        schema=schema,
        data=data,
        pages=pages,
        reactions=reactions,
        wording=wording,
        callback_url=_CALLBACK,
        timeout_at=datetime.now(UTC) + timedelta(seconds=timeout_in),
        recipient=recipient,
        sensitive=False,
        **extra,
    )


_FORM_SCHEMA = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}


async def test_text_ask_sends_force_reply_and_stores_correlation(http_recorder, fake_redis):
    await TelegramChannel().deliver(_delivery())

    assert len(http_recorder.requests) == 1
    request = http_recorder.requests[0]
    assert str(request.url) == f"https://api.telegram.org/bot{_TOKEN}/sendMessage"
    body = json.loads(request.content)
    # No caller recipient -> the operator default is the target chat.
    assert body["chat_id"] == "777"
    assert body["text"].startswith("Which one?")
    assert "(Answer before " in body["text"]
    assert body["reply_markup"] == {"force_reply": True, "input_field_placeholder": "Reply to answer"}

    # A Correlation record stands under the message's anchor for the remaining budget, and the
    # anchor itself under the question's id.
    assert set(fake_redis.store) == {"channel:telegram:corr:123456:777:42", "channel:telegram:ask:int-1"}
    entry = _stored_correlation(fake_redis)
    assert entry.callback_url == _CALLBACK
    assert entry.interaction_id == "int-1"
    assert 599 <= fake_redis.ttls["channel:telegram:corr:123456:777:42"] <= 601


async def test_select_renders_options_as_inline_keyboard(http_recorder, fake_redis):
    # A select ask renders its options as a native
    # inline keyboard, one callback button per option (callback_data = the index),
    # and keeps the option list in a side record so an inbound tap maps back to text.
    await TelegramChannel().deliver(_delivery(answer_format="select", options=["red", "blue"]))

    body = json.loads(http_recorder.requests[0].content)
    # No numbered/guided option text — the buttons carry the choices.
    assert "Reply with one of the options above." not in body["text"]
    assert body["text"].startswith("Which one?")
    assert body["reply_markup"] == {
        "inline_keyboard": [
            [{"text": "red", "callback_data": "0"}],
            [{"text": "blue", "callback_data": "1"}],
        ]
    }
    assert "force_reply" not in json.dumps(body)
    # Both the correlation (for the ladder) and the option side record are stored,
    # keyed by the chat-scoped anchor {chat_id}:{message_id}, TTL = the remaining budget.
    assert set(fake_redis.store) == {
        "channel:telegram:corr:123456:777:42",
        "channel:telegram:ask:int-1",
        "channel:telegram:opts:123456:777:42",
    }
    assert _stored_correlation(fake_redis).callback_url == _CALLBACK
    # The side record maps each button's wire token back to its option; an ask carries no
    # author-set ids, so the token is the index and id/description are null.
    assert json.loads(fake_redis.store["channel:telegram:opts:123456:777:42"]) == _records(
        ("0", "red", None, None), ("1", "blue", None, None)
    )
    assert 599 <= fake_redis.ttls["channel:telegram:opts:123456:777:42"] <= 601


async def test_text_ask_with_suggested_replies_renders_inline_keyboard(http_recorder, fake_redis):
    # A text ask MAY carry suggested replies (contract): they render as the same
    # inline keyboard, and a tap submits the option text as the free-text answer.
    await TelegramChannel().deliver(_delivery(answer_format="text", options=["yes please", "no thanks"]))

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {
        "inline_keyboard": [
            [{"text": "yes please", "callback_data": "0"}],
            [{"text": "no thanks", "callback_data": "1"}],
        ]
    }
    assert set(fake_redis.store) == {
        "channel:telegram:corr:123456:777:42",
        "channel:telegram:ask:int-1",
        "channel:telegram:opts:123456:777:42",
    }
    assert json.loads(fake_redis.store["channel:telegram:opts:123456:777:42"]) == _records(
        ("0", "yes please", None, None), ("1", "no thanks", None, None)
    )


async def test_deliver_sends_image_media_then_question(http_recorder, fake_redis, media_fetch):
    # An image media item is sent as its own sendPhoto message BEFORE the question;
    # a link item is appended to the question text as a labelled line.
    media = [
        MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/a.png", caption="a diagram"),
        MediaItem(kind=MediaKind.LINK, url="https://docs.test/spec", caption="the spec"),
    ]
    delivery = ChannelDelivery(
        interaction_id="int-1",
        question="Approve?",
        answer_format="text",
        media=media,
        callback_url=_CALLBACK,
        timeout_at=datetime.now(UTC) + timedelta(seconds=600),
        sensitive=False,
    )
    await TelegramChannel().deliver(delivery)

    assert sent_methods(http_recorder.requests) == ["sendPhoto", "sendMessage"]
    photo = multipart_parts(http_recorder.requests[0])
    assert set(photo) == {"chat_id", "photo", "caption"}
    assert photo["photo"].content == b"png-bytes"
    assert photo["caption"].content == b"a diagram"
    text = json.loads(http_recorder.requests[1].content)["text"]
    assert text.startswith("Approve?")
    assert "the spec: https://docs.test/spec" in text


async def test_deliver_rejects_data_uri_image_before_any_send(http_recorder, fake_redis):
    from tai42_contract.channels import ChannelInputError

    media = [MediaItem(kind=MediaKind.IMAGE, url="data:image/png;base64,AAAA", caption=None)]
    delivery = ChannelDelivery(
        interaction_id="int-1",
        question="Approve?",
        answer_format="text",
        media=media,
        callback_url=_CALLBACK,
        timeout_at=datetime.now(UTC) + timedelta(seconds=600),
        sensitive=False,
    )
    with pytest.raises(ChannelInputError, match="data: image"):
        await TelegramChannel().deliver(delivery)
    # Refused up front: nothing was sent and no correlation was stored.
    assert http_recorder.requests == []
    assert fake_redis.store == {}


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_tier1_sends_url_button_and_skips_correlation(http_recorder, fake_redis, answer_format: str):
    await TelegramChannel().deliver(_delivery(answer_format=answer_format))

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "Answer", "url": _CALLBACK}]]}
    assert "force_reply" not in json.dumps(body)
    assert "Reply with" not in body["text"]
    assert body["text"].startswith("Which one?")
    assert "(Answer before " in body["text"]
    assert fake_redis.store == {}


def test_channel_advertises_form_delivery():
    # The capability flag the ask helper reads before handing a form ticket here.
    assert TelegramChannel.supports_form_delivery is True


def test_channel_advertises_form_reaction():
    # A reacting form is honored ONLY because the server-rendered callback page (which the
    # webview opens) now posts its on-change reaction round-trip to the ticket react door —
    # the ticket in the page's address IS the capability. The ask helper reads this flag
    # before admitting a reacting form; absent it, a reacting form to Telegram is refused.
    assert TelegramChannel.supports_form_reaction is True


async def test_reacting_form_webview_opens_the_ticket_page(http_recorder, fake_redis):
    # A reacting form is delivered exactly as any form: a web_app button opening the ticket
    # callback page. That page routes the reaction (via its /react sibling), so Telegram
    # needs no reaction wiring of its own — the webview just opens the page.
    from tai42_contract.interactions.models import FormReactions

    delivery = _delivery(
        answer_format="form",
        schema=_FORM_SCHEMA,
        reactions=FormReactions(field_changed=list(_FORM_SCHEMA["properties"])),
    )
    await TelegramChannel().deliver(delivery)

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "Fill form", "web_app": {"url": _CALLBACK}}]]}
    # Still a private-chat web_app button, still no correlation/inbound leg.
    assert fake_redis.store == {}


async def test_form_sends_web_app_button_and_skips_correlation(http_recorder, fake_redis):
    await TelegramChannel().deliver(_delivery(answer_format="form", schema=_FORM_SCHEMA))

    assert len(http_recorder.requests) == 1
    request = http_recorder.requests[0]
    assert str(request.url) == f"https://api.telegram.org/bot{_TOKEN}/sendMessage"
    body = json.loads(request.content)
    assert body["chat_id"] == "777"
    assert body["text"].startswith("Which one?")
    assert "(Answer before " in body["text"]
    # No options text — a form frame carries none.
    assert "Reply with" not in body["text"]
    # A web_app button (in-chat webview), not a url button; no force_reply.
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "Fill form", "web_app": {"url": _CALLBACK}}]]}
    assert "force_reply" not in json.dumps(body)
    # The callback page posts the answer itself: no correlation, no inbound leg.
    assert fake_redis.store == {}


async def test_form_with_per_send_data_and_pages_is_pass_through_to_the_callback_page(http_recorder, fake_redis):
    # Telegram delivers a form as a web_app button opening the callback page — the page
    # renders the per-send values/options/pages, so the delivery ignores them and the
    # button is unchanged. The new fields must NOT disturb the send or be dropped loudly.
    from tai42_contract.interactions.models import FieldElement, FormData, FormOption, FormPage

    delivery = _delivery(
        answer_format="form",
        schema=_FORM_SCHEMA,
        data=FormData(values={"note": "hi"}, options={"name": [FormOption(value="r", label="Red")]}),
        pages=[
            FormPage(title="Step", elements=[FieldElement(kind="field", name=n) for n in _FORM_SCHEMA["properties"]])
        ],
    )
    await TelegramChannel().deliver(delivery)

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "Fill form", "web_app": {"url": _CALLBACK}}]]}
    assert fake_redis.ttls == {}


async def test_transport_error_single_attempt_token_free(http_recorder, fake_redis):
    def responder(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    http_recorder.responder = responder
    with pytest.raises(ChannelDeliveryError, match="sendMessage failed") as excinfo:
        await TelegramChannel().deliver(_delivery())
    assert len(http_recorder.requests) == 1
    assert _TOKEN not in str(excinfo.value)


async def test_non_200_json_error_surfaces_full_detail(http_recorder, fake_redis):
    # Telegram answers its structured error on the HTTP-error status too — the non-200
    # arm routes _error_detail, so error_code/description/parameters all surface.
    http_recorder.responder = lambda request: httpx.Response(
        403,
        json={
            "ok": False,
            "error_code": 403,
            "description": "Forbidden: bot was blocked by the user",
            "parameters": {"retry_after": 2},
        },
    )
    with pytest.raises(ChannelDeliveryError, match="sendMessage rejected") as excinfo:
        await TelegramChannel().deliver(_delivery())
    assert "error_code=403" in str(excinfo.value)
    assert 'parameters={"retry_after":2}' in str(excinfo.value)
    assert "int-1" in str(excinfo.value)
    assert _TOKEN not in str(excinfo.value)


async def test_non_200_non_json_body_falls_back_to_bounded_text(http_recorder, fake_redis):
    http_recorder.responder = lambda request: httpx.Response(500, text="<html>" + "x" * 2000 + "</html>")
    with pytest.raises(ChannelDeliveryError, match="sendMessage rejected") as excinfo:
        await TelegramChannel().deliver(_delivery())
    assert "int-1" in str(excinfo.value)
    assert len(str(excinfo.value)) < 600  # detail bounded to 500 chars
    assert _TOKEN not in str(excinfo.value)


async def test_non_json_body_raises(http_recorder, fake_redis):
    http_recorder.responder = lambda request: httpx.Response(200, text="not json")
    with pytest.raises(ChannelDeliveryError, match="body that is not a JSON object") as excinfo:
        await TelegramChannel().deliver(_delivery())
    assert "int-1" in str(excinfo.value)
    assert _TOKEN not in str(excinfo.value)


async def test_ok_false_echoes_error_code_and_description(http_recorder, fake_redis):
    http_recorder.responder = lambda request: httpx.Response(
        200, json={"ok": False, "error_code": 429, "description": "Too Many Requests"}
    )
    with pytest.raises(ChannelDeliveryError, match="error_code=429") as excinfo:
        await TelegramChannel().deliver(_delivery())
    assert "Too Many Requests" in str(excinfo.value)
    assert _TOKEN not in str(excinfo.value)


@pytest.mark.parametrize(
    "body",
    [
        {"ok": True},
        {"ok": True, "result": None},
        {"ok": True, "result": {}},
        {"ok": True, "result": {"message_id": "42"}},
    ],
)
async def test_ok_true_without_message_id_raises(http_recorder, fake_redis, body: dict):
    http_recorder.responder = lambda request: httpx.Response(200, json=body)
    with pytest.raises(ChannelDeliveryError, match=r"carried no result\.message_id") as excinfo:
        await TelegramChannel().deliver(_delivery())
    assert "int-1" in str(excinfo.value)
    assert _TOKEN not in str(excinfo.value)
    assert fake_redis.store == {}


@pytest.mark.parametrize(
    "result", [{"message_id": 42}, {"message_id": 42, "chat": None}, {"message_id": 42, "chat": {}}]
)
async def test_ok_true_without_chat_id_raises(http_recorder, fake_redis, result: dict):
    # A send that reports its message_id but no numeric result.chat.id is a loud error:
    # the anchor is keyed by the authoritative chat id, so a reply could never be routed
    # back without it. Nothing is stored.
    http_recorder.responder = lambda request: httpx.Response(200, json={"ok": True, "result": result})
    with pytest.raises(ChannelDeliveryError, match=r"carried no result\.chat\.id") as excinfo:
        await TelegramChannel().deliver(_delivery())
    assert "int-1" in str(excinfo.value)
    assert _TOKEN not in str(excinfo.value)
    assert fake_redis.store == {}


async def test_deliver_options_store_failure_is_loud(http_recorder, fake_redis, monkeypatch: pytest.MonkeyPatch):
    # The correlation is stored, but persisting the option side record fails: a select
    # ask's button taps could never be routed, so the send raises rather than silently
    # dropping the keyboard mapping (a typed reply would still resolve via the correlation).
    async def broken_set_options(*args: object, **kwargs: object) -> None:
        raise RuntimeError("opts store down")

    monkeypatch.setattr("tai42_channel_telegram.channel.set_options", broken_set_options)
    with pytest.raises(ChannelDeliveryError, match="button taps cannot be routed") as excinfo:
        await TelegramChannel().deliver(_delivery(answer_format="select", options=["red", "blue"]))
    assert "was sent" in str(excinfo.value)


async def test_notify_options_store_failure_is_loud(http_recorder, fake_redis, monkeypatch: pytest.MonkeyPatch):
    # A notify's options render as a keyboard whose taps bridge via the side record;
    # a failure persisting that record is loud (the taps could never be routed).
    async def broken_set_options(*args: object, **kwargs: object) -> None:
        raise RuntimeError("opts store down")

    monkeypatch.setattr("tai42_channel_telegram.channel.set_options", broken_set_options)
    options: list[Option] = [ReplyOption(text="a"), ReplyOption(text="b")]
    with pytest.raises(ChannelDeliveryError, match="button taps cannot be routed") as excinfo:
        await TelegramChannel().notify(ChannelNotification(message="Pick one:", options=options))
    assert "was sent" in str(excinfo.value)


async def test_budget_spent_during_send_raises_without_storing(http_recorder, fake_redis):
    def slow_responder(request: httpx.Request) -> httpx.Response:
        time.sleep(0.2)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42, "chat": {"id": 777}}})

    http_recorder.responder = slow_responder
    with pytest.raises(ChannelDeliveryError, match="cannot be routed"):
        await TelegramChannel().deliver(_delivery(timeout_in=0.05))
    assert len(http_recorder.requests) == 1
    assert fake_redis.store == {}


async def test_held_anchor_is_loud_and_keeps_the_held_record(http_recorder, fake_redis):
    held = Correlation(
        callback_url="https://example.test/api/interactions/callback/other",
        interaction_id="int-0",
        ttl_deadline=datetime.now(UTC) + timedelta(seconds=600),
    )
    fake_redis.store["channel:telegram:corr:123456:777:42"] = held.model_dump_json()

    with pytest.raises(ChannelDeliveryError, match="cannot be routed") as excinfo:
        await TelegramChannel().deliver(_delivery())
    assert "already held" in str(excinfo.value)
    assert _stored_correlation(fake_redis).interaction_id == "int-0"


async def test_correlation_store_failure_is_loud(http_recorder, fake_redis, monkeypatch: pytest.MonkeyPatch):
    async def broken_set(key: str, value: str, ex: int | None = None) -> None:
        raise RuntimeError("redis down")

    monkeypatch.setattr(fake_redis, "set", broken_set)
    with pytest.raises(ChannelDeliveryError, match="cannot be routed") as excinfo:
        await TelegramChannel().deliver(_delivery())
    assert "was sent" in str(excinfo.value)


async def test_no_default_connection_names_the_setting_before_any_other_check(
    http_recorder, fake_redis, monkeypatch: pytest.MonkeyPatch
):
    # The delivery also names an unlisted recipient AND an expired deadline —
    # the connection is read first, so the config error is the one that raises.
    monkeypatch.delenv("CHANNEL_TELEGRAM_DEFAULT_CONNECTION")
    reset_all_settings()
    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_TELEGRAM_DEFAULT_CONNECTION"):
        await TelegramChannel().deliver(_delivery(recipient="666", timeout_in=-10))
    assert http_recorder.requests == []


async def test_caller_recipient_on_allowlist_sends_to_it(http_recorder, fake_redis):
    await TelegramChannel().deliver(_delivery(recipient="888"))

    assert len(http_recorder.requests) == 1
    body = json.loads(http_recorder.requests[0].content)
    assert body["chat_id"] == "888"
    # The anchor is scoped by the target chat 888, not the operator default.
    assert set(fake_redis.store) == {"channel:telegram:corr:123456:888:42", "channel:telegram:ask:int-1"}
    assert _stored_correlation(fake_redis, "channel:telegram:corr:123456:888:42").callback_url == _CALLBACK


async def test_at_username_recipient_scopes_keys_by_numeric_response_chat_id(
    http_recorder, fake_redis, monkeypatch: pytest.MonkeyPatch
):
    # REGRESSION: the writer scoped its anchors by the configured recipient STRING, so an
    # ``@username`` recipient wrote keys under ``@username:{message_id}`` while the inbound
    # reader derives the NUMERIC ``chat.id`` from the update — the two never matched and the
    # reply/tap could not resolve. The writer now scopes by the response's authoritative
    # numeric ``result.chat.id``, so an ``@username`` delivery's keys use the numeric id.
    monkeypatch.setenv("CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS", "@mychannel")
    reset_all_settings()
    numeric_chat_id = -1001234567890  # what Telegram resolves @mychannel to, returned in result.chat.id

    def responder(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42, "chat": {"id": numeric_chat_id}}})

    http_recorder.responder = responder

    await TelegramChannel().deliver(_delivery(answer_format="select", options=["red", "blue"], recipient="@mychannel"))

    # The send addressed the @username verbatim ...
    assert json.loads(http_recorder.requests[0].content)["chat_id"] == "@mychannel"
    # ... but both anchors key by the NUMERIC chat id from the response, never "@mychannel".
    corr_key = f"channel:telegram:corr:123456:{numeric_chat_id}:42"
    opts_key = f"channel:telegram:opts:123456:{numeric_chat_id}:42"
    assert set(fake_redis.store) == {corr_key, opts_key, "channel:telegram:ask:int-1"}
    assert not any("@mychannel" in k for k in fake_redis.store)

    # Reader resolution: the inbound door derives the same numeric id from an update, so its
    # scoped-key lookups (via the same helpers) hit exactly these records.
    from tai42_channel_telegram.correlation import get_options, scoped_correlation_key, telegram_correlation_store

    resolved = await telegram_correlation_store.get_correlation(
        scoped_correlation_key("123456", str(numeric_chat_id), "42")
    )
    assert resolved is not None
    assert resolved.interaction_id == "int-1"
    stored = await get_options(scoped_correlation_key("123456", str(numeric_chat_id), "42"))
    assert stored is not None
    assert [(option.callback_data, option.text) for option in stored] == [("0", "red"), ("1", "blue")]


async def test_caller_recipient_not_on_allowlist_refuses_without_sending(http_recorder, fake_redis):
    with pytest.raises(ChannelDeliveryError, match="not on CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS"):
        await TelegramChannel().deliver(_delivery(recipient="666"))
    assert http_recorder.requests == []
    assert fake_redis.store == {}


async def test_caller_recipient_with_empty_allowlist_refuses(
    http_recorder, fake_redis, monkeypatch: pytest.MonkeyPatch
):
    # An empty allowlist allows NO caller-supplied recipient — not even the
    # operator default's own address (the default is trusted only when the
    # caller names nothing).
    monkeypatch.delenv("CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS")
    reset_all_settings()
    with pytest.raises(ChannelDeliveryError, match="not on CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS"):
        await TelegramChannel().deliver(_delivery(recipient="777"))
    assert http_recorder.requests == []
    assert fake_redis.store == {}


async def test_no_recipient_and_no_default_raises_naming_var(
    http_recorder, fake_redis, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("CHANNEL_TELEGRAM_DEFAULT_RECIPIENT")
    monkeypatch.delenv("CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS")
    reset_all_settings()
    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_TELEGRAM_DEFAULT_RECIPIENT"):
        await TelegramChannel().deliver(_delivery())
    assert http_recorder.requests == []


# --- The caller's wording on the platform-drawn open button and the reply input ---


async def test_form_web_app_button_reads_wording_form_open(http_recorder, fake_redis):
    # The form's open button is the web_app inline button; its text is the caller's
    # ``wording.form.open`` when set, in the end-user's language.
    await TelegramChannel().deliver(
        _delivery(
            answer_format="form",
            schema=_FORM_SCHEMA,
            wording=Wording(form=FormWording(open="Rellenar formulario")),
        )
    )

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {
        "inline_keyboard": [[{"text": "Rellenar formulario", "web_app": {"url": _CALLBACK}}]]
    }


async def test_form_web_app_button_defaults_when_wording_absent(http_recorder, fake_redis):
    # No ``wording`` -> the platform's own word.
    await TelegramChannel().deliver(_delivery(answer_format="form", schema=_FORM_SCHEMA))

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "Fill form", "web_app": {"url": _CALLBACK}}]]}


async def test_form_web_app_button_defaults_when_form_chapter_sets_only_cancel(http_recorder, fake_redis):
    # ``wording.form`` present but with no ``open`` (only ``cancel``, which Telegram's webview
    # chrome draws, not this channel) -> the open button still shows the platform's word.
    await TelegramChannel().deliver(
        _delivery(answer_format="form", schema=_FORM_SCHEMA, wording=Wording(form=FormWording(cancel="Cerrar")))
    )

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "Fill form", "web_app": {"url": _CALLBACK}}]]}
    # The cancel/back labels name Telegram's own webview chrome — nothing this channel draws.
    assert "Cerrar" not in json.dumps(body)


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_tier1_url_button_reads_wording_answer_open(http_recorder, fake_redis, answer_format: str):
    # The Tier-1 (confirm/external) open button is the url inline button; its text is the
    # caller's ``wording.answer.open`` when set.
    await TelegramChannel().deliver(
        _delivery(answer_format=answer_format, wording=Wording(answer=AnswerWording(open="Responder ahora")))
    )

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "Responder ahora", "url": _CALLBACK}]]}


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_tier1_url_button_defaults_when_wording_absent(http_recorder, fake_redis, answer_format: str):
    await TelegramChannel().deliver(_delivery(answer_format=answer_format))

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "Answer", "url": _CALLBACK}]]}


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_tier1_confirm_label_is_not_drawn_by_telegram(http_recorder, fake_redis, answer_format: str):
    # ``wording.answer.confirm`` labels the affirmative button on the callback confirm PAGE,
    # which Telegram does not render — it only draws the open (url) button. The confirm word
    # must never leak onto the Telegram message.
    await TelegramChannel().deliver(
        _delivery(
            answer_format=answer_format,
            wording=Wording(answer=AnswerWording(open="Abrir", confirm="Sí, confirmo")),
        )
    )

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "Abrir", "url": _CALLBACK}]]}
    assert "Sí, confirmo" not in json.dumps(body)


async def test_force_reply_placeholder_reads_reply_hint(http_recorder, fake_redis):
    # A text ask with no options draws a force_reply whose placeholder is the caller's
    # ``wording.answer.reply_hint`` when set.
    await TelegramChannel().deliver(
        _delivery(answer_format="text", wording=Wording(answer=AnswerWording(reply_hint="Escribe tu respuesta")))
    )

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {"force_reply": True, "input_field_placeholder": "Escribe tu respuesta"}


async def test_force_reply_placeholder_defaults_when_reply_hint_absent(http_recorder, fake_redis):
    await TelegramChannel().deliver(_delivery(answer_format="text"))

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {"force_reply": True, "input_field_placeholder": "Reply to answer"}


async def test_reply_hint_within_64_chars_accepted(http_recorder, fake_redis):
    hint = "x" * 64
    await TelegramChannel().deliver(
        _delivery(answer_format="text", wording=Wording(answer=AnswerWording(reply_hint=hint)))
    )

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {"force_reply": True, "input_field_placeholder": hint}


async def test_reply_hint_over_64_chars_refused_before_any_send(http_recorder, fake_redis):
    # Telegram caps ``force_reply.input_field_placeholder`` at 1-64 characters; a longer hint
    # is a permanent input refusal raised BEFORE any send, so nothing lands and no correlation
    # is stored.
    from tai42_contract.channels import ChannelInputError

    with pytest.raises(ChannelInputError, match="1-64 characters"):
        await TelegramChannel().deliver(
            _delivery(answer_format="text", wording=Wording(answer=AnswerWording(reply_hint="y" * 65)))
        )
    assert http_recorder.requests == []
    assert fake_redis.store == {}


async def test_reply_hint_over_cap_with_media_sends_nothing(http_recorder, fake_redis):
    # The hint guard runs before the file-media prelude: an over-cap hint on an ask that also
    # carries media lands neither the media nor the message.
    from tai42_contract.channels import ChannelInputError

    delivery = ChannelDelivery(
        interaction_id="int-1",
        question="Which one?",
        answer_format="text",
        media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/a.png", caption=None)],
        wording=Wording(answer=AnswerWording(reply_hint="z" * 65)),
        callback_url=_CALLBACK,
        timeout_at=datetime.now(UTC) + timedelta(seconds=600),
        sensitive=False,
    )
    with pytest.raises(ChannelInputError, match="1-64 characters"):
        await TelegramChannel().deliver(delivery)
    assert http_recorder.requests == []
    assert fake_redis.store == {}


async def test_reply_hint_not_drawn_when_options_present(http_recorder, fake_redis):
    # A text ask carrying suggested replies draws the inline keyboard, which REPLACES the
    # reply prompt — so ``reply_hint`` names no control here and is not drawn. An over-cap
    # hint is accepted silently (there is no placeholder to overflow) and the keyboard stands.
    await TelegramChannel().deliver(
        _delivery(
            answer_format="text",
            options=["yes please", "no thanks"],
            wording=Wording(answer=AnswerWording(reply_hint="w" * 65)),
        )
    )

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {
        "inline_keyboard": [
            [{"text": "yes please", "callback_data": "0"}],
            [{"text": "no thanks", "callback_data": "1"}],
        ]
    }
    assert "force_reply" not in json.dumps(body)
    assert "input_field_placeholder" not in json.dumps(body)


async def test_choice_label_draws_nothing_on_a_select_ask(http_recorder, fake_redis):
    # Telegram draws a select ask's choices as an inline keyboard (no list-opening button),
    # so ``wording.choice.label`` names no control here and is drawn nowhere.
    await TelegramChannel().deliver(
        _delivery(
            answer_format="select",
            options=["red", "blue"],
            wording=Wording(choice=ChoiceWording(label="Elegir una opción")),
        )
    )

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {
        "inline_keyboard": [
            [{"text": "red", "callback_data": "0"}],
            [{"text": "blue", "callback_data": "1"}],
        ]
    }
    assert "Elegir una opción" not in json.dumps(body)


async def test_form_title_draws_nothing_on_telegram(http_recorder, fake_redis):
    # The form's heading is the callback PAGE's, not Telegram's; ``wording.form.title`` is drawn
    # nowhere on the chat message (only the web_app open button).
    await TelegramChannel().deliver(
        _delivery(answer_format="form", schema=_FORM_SCHEMA, wording=Wording(form=FormWording(title="Mi formulario")))
    )

    body = json.loads(http_recorder.requests[0].content)
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "Fill form", "web_app": {"url": _CALLBACK}}]]}
    assert "Mi formulario" not in json.dumps(body)


# --- The deadline line (wording.lines.deadline), drawn on EVERY format ---


@pytest.mark.parametrize(
    ("answer_format", "options", "schema"),
    [
        ("text", None, None),
        ("select", ["red", "blue"], None),
        ("confirm", None, None),
        ("external", None, None),
        ("form", None, _FORM_SCHEMA),
    ],
)
async def test_deadline_line_reads_wording_lines_deadline(
    http_recorder, fake_redis, answer_format: str, options, schema
):
    # Every question's text ends with a deadline line; its sentence is the caller's
    # ``wording.lines.deadline`` when set, with the ``{deadline}`` token filled by this
    # channel's own formatted instant (the FORMAT stays the channel's). Drawn on EVERY
    # format — a form and a Tier-1 ask included.
    await TelegramChannel().deliver(
        _delivery(
            answer_format=answer_format,
            options=options,
            schema=schema,
            wording=Wording(lines=LineWording(deadline="Responde antes del {deadline}.")),
        )
    )

    body = json.loads(http_recorder.requests[0].content)
    assert "Responde antes del " in body["text"]
    # The platform default is replaced, and the token is substituted (never left literal).
    assert "(Answer before " not in body["text"]
    assert "{deadline}" not in body["text"]


async def test_deadline_line_defaults_when_wording_absent(http_recorder, fake_redis):
    # No ``wording.lines.deadline`` -> the platform's own deadline line, token substituted.
    await TelegramChannel().deliver(_delivery(answer_format="text"))

    body = json.loads(http_recorder.requests[0].content)
    assert "(Answer before " in body["text"]
    assert "{deadline}" not in body["text"]


@pytest.mark.parametrize(
    ("zone", "shown"), [("Asia/Jerusalem", "2026-07-01 14:00 IDT"), (None, "2026-07-01 11:00 UTC")]
)
def test_the_deadline_is_a_clock_time_in_the_questions_zone(zone: str | None, shown: str):
    deadline = datetime(2026, 7, 1, 11, tzinfo=UTC)
    delivery = _delivery(answer_format="text").model_copy(update={"timeout_at": deadline, "time_zone": zone})
    assert _deadline_line(delivery) == f"(Answer before {shown}.)"


async def test_lines_answer_link_draws_nothing_on_telegram(http_recorder, fake_redis):
    # Telegram draws a url button (not an answer-link sentence) for a Tier-1 ask, so
    # ``wording.lines.answer_link`` names no control here: the message text is unchanged by it
    # (the url rides the button, not the body).
    await TelegramChannel().deliver(
        _delivery(answer_format="confirm", wording=Wording(lines=LineWording(answer_link="Abre aquí: {url}")))
    )

    body = json.loads(http_recorder.requests[0].content)
    assert "Abre aquí" not in body["text"]
    assert _CALLBACK not in body["text"]


async def test_lines_reply_and_options_draw_nothing_on_a_select_ask(http_recorder, fake_redis):
    # A select ask draws an inline keyboard, not a reply instruction or an options sentence,
    # so ``wording.lines.reply`` / ``options`` name no control here: the message text is
    # unchanged by them (only the default deadline line is drawn).
    await TelegramChannel().deliver(
        _delivery(
            answer_format="select",
            options=["red", "blue"],
            wording=Wording(lines=LineWording(reply="Responde en este hilo.", options="Opciones: {options}")),
        )
    )

    body = json.loads(http_recorder.requests[0].content)
    assert body["text"].startswith("Which one?")
    assert "Responde en este hilo." not in body["text"]
    assert "Opciones:" not in body["text"]
    assert "{options}" not in body["text"]


# --- The parked correlation carries the ask's digression policy and wording ---


@pytest.mark.parametrize(
    ("answer_format", "options"),
    [("text", None), ("select", ["red", "blue"])],
)
async def test_stored_correlation_carries_on_mismatch_and_wording_from_delivery(
    http_recorder, fake_redis, answer_format: str, options
):
    # The record the shared answer ladder reads must carry the ask's ``on_mismatch`` policy
    # and its per-send ``wording``, copied from the delivery and round-tripped through the
    # store's JSON. Absent them the ladder would always fall back to the built-in sentence and
    # the safe retry policy — the bug this seam fixes.
    wording = Wording(answer=AnswerWording(rejected="Por favor responde sí o no. {reason}"))
    await TelegramChannel().deliver(
        _delivery(
            answer_format=answer_format,
            options=options,
            wording=wording,
            on_mismatch=AnswerMismatchPolicy.BRIDGE,
        )
    )

    entry = _stored_correlation(fake_redis)
    assert entry.on_mismatch is AnswerMismatchPolicy.BRIDGE
    assert entry.wording == wording


async def test_stored_correlation_defaults_when_delivery_sets_neither(http_recorder, fake_redis):
    # A delivery that sets neither -> the record carries the safe retry default and no wording,
    # so the ladder draws the built-in sentence.
    await TelegramChannel().deliver(_delivery(answer_format="text"))

    entry = _stored_correlation(fake_redis)
    assert entry.on_mismatch is AnswerMismatchPolicy.RETRY
    assert entry.wording is None


# --- A question longer than one message ---


async def test_a_question_over_the_message_cap_goes_in_pieces_the_last_one_answerable(http_recorder, fake_redis):
    ids = iter(range(50, 60))
    http_recorder.responder = lambda request: httpx.Response(
        200, json={"ok": True, "result": {"message_id": next(ids), "chat": {"id": 777}}}
    )
    question = "word " * 1700  # 8500 characters: three messages
    delivery = _delivery(answer_format="select", options=["red", "blue"]).model_copy(update={"question": question})

    outcome = await TelegramChannel().deliver(delivery)

    bodies = [json.loads(request.content) for request in http_recorder.requests]
    assert sent_methods(http_recorder.requests) == ["sendMessage"] * 3
    assert all(len(body["text"]) <= 4096 for body in bodies)
    assert "".join(body["text"] for body in bodies) == _question_text(delivery)
    assert ["reply_markup" in body for body in bodies] == [False, False, True]
    assert outcome.message_ids == ["50", "51", "52"]
    assert set(fake_redis.store) == {
        "channel:telegram:corr:123456:777:52",
        "channel:telegram:ask:int-1",
        "channel:telegram:opts:123456:777:52",
    }


# --- A failure once a part of the question is out ---


def _throttled_question(request: httpx.Request) -> httpx.Response:
    """Takes a file; answers the question's own message with a rate limit."""
    if request.url.path.endswith("/sendMessage"):
        return httpx.Response(429, json={"ok": False, "error_code": 429, "parameters": {"retry_after": 3}})
    return httpx.Response(200, json={"ok": True, "result": {"message_id": 42, "chat": {"id": 777}}})


async def test_a_transient_failure_after_a_file_went_out_is_not_retryable(http_recorder, fake_redis, media_fetch):
    # A fresh attempt would send the file a second time.
    http_recorder.responder = _throttled_question
    media = [MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/a.png")]

    with pytest.raises(ChannelDeliveryError, match=r"after delivering \['42'\]") as excinfo:
        await TelegramChannel().deliver(_delivery().model_copy(update={"media": media}))

    assert excinfo.value.retryable is False
    assert _TOKEN not in str(excinfo.value)
    assert fake_redis.store == {}


async def test_a_transient_failure_before_anything_went_out_stays_retryable(http_recorder, fake_redis):
    http_recorder.responder = _throttled_question

    with pytest.raises(ChannelDeliveryError) as excinfo:
        await TelegramChannel().deliver(_delivery())

    assert (excinfo.value.retryable, excinfo.value.retry_after) == (True, 3.0)


async def test_the_question_of_a_route_goes_out_as_the_routes_bot(http_recorder, fake_redis, connectors):
    connectors.connect("222", "222:other-token", "0b7e4b5e-1111-4a6b-9c55-000000000002")

    outcome = await TelegramChannel().deliver(_delivery(recipient="555").model_copy(update={"sender_identity": "222"}))

    assert str(http_recorder.requests[0].url) == "https://api.telegram.org/bot222:other-token/sendMessage"
    assert outcome.our_identity == "222"
    assert "channel:telegram:corr:222:555:42" in fake_redis.store
    assert connectors.reads == [("account", "telegram", "222")]


async def test_an_ask_anchor_that_cannot_be_kept_is_loud(http_recorder, fake_redis, monkeypatch: pytest.MonkeyPatch):
    async def broken_keep(*args: object, **kwargs: object) -> None:
        raise RuntimeError("store down")

    monkeypatch.setattr("tai42_channel_telegram.channel.keep_ask_anchor", broken_keep)
    with pytest.raises(ChannelDeliveryError, match="could not be released once it ends") as excinfo:
        await TelegramChannel().deliver(_delivery())
    assert "was sent" in str(excinfo.value)
