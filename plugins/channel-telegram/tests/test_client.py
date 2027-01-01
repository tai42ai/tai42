"""The vendor client: one classification of the Bot API's answers, read by every call, and the upload of a file.

Each failure asserts that the bot token never leaks into the error text.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

import httpx
import pytest
from tai42_contract.channels import ChannelDeliveryError

from tai42_channel_telegram.client import (
    FilePart,
    TelegramRefusedError,
    answer_callback_query,
    call_method,
    get_file,
    send_chat_action,
    send_file,
    set_message_reaction,
)

from .conftest import _TOKEN, multipart_parts

_PART = FilePart(field="document", filename="report.csv", content=b"a,b\n1,2\n", mime_type="text/csv")

_CALLS: list[tuple[str, Callable[[], Awaitable[object]]]] = [
    ("sendMessage", lambda: call_method(_TOKEN, "sendMessage", {"chat_id": "1", "text": "hi"}, context="chat 1")),
    ("sendDocument", lambda: send_file(_TOKEN, "sendDocument", {"chat_id": "1"}, _PART, "chat 1")),
    ("getFile", lambda: get_file(_TOKEN, "file-1")),
    ("sendChatAction", lambda: send_chat_action(_TOKEN, 555, "typing")),
    ("setMessageReaction", lambda: set_message_reaction(_TOKEN, 555, 42, "👍")),
    ("answerCallbackQuery", lambda: answer_callback_query(_TOKEN, "cb-1")),
]
_every_call = pytest.mark.parametrize(("method", "call"), _CALLS, ids=[method for method, _ in _CALLS])


@_every_call
async def test_a_transport_fault_is_retryable(http_recorder, method: str, call):
    def responder(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    http_recorder.responder = responder
    with pytest.raises(ChannelDeliveryError, match=f"{method} failed") as excinfo:
        await call()
    assert excinfo.value.retryable is True
    assert not isinstance(excinfo.value, TelegramRefusedError)
    assert _TOKEN not in str(excinfo.value)


@_every_call
@pytest.mark.parametrize("status", [408, 429, 500, 502])
async def test_a_transient_status_is_retryable(http_recorder, method: str, call, status: int):
    http_recorder.responder = lambda request: httpx.Response(
        status, json={"ok": False, "error_code": status, "description": "try later"}
    )
    with pytest.raises(ChannelDeliveryError, match=f"{method} rejected .*error_code={status}") as excinfo:
        await call()
    assert excinfo.value.retryable is True
    assert excinfo.value.retry_after is None
    assert not isinstance(excinfo.value, TelegramRefusedError)
    assert _TOKEN not in str(excinfo.value)


@_every_call
@pytest.mark.parametrize("status", [200, 400, 401, 403, 404])
async def test_a_permanent_answer_is_a_refusal_carrying_the_vendors_text(http_recorder, method: str, call, status: int):
    http_recorder.responder = lambda request: httpx.Response(
        status, json={"ok": False, "error_code": 400, "description": "Bad Request: not possible"}
    )
    with pytest.raises(TelegramRefusedError, match=f"{method} rejected .*error_code=400") as excinfo:
        await call()
    assert excinfo.value.description == "Bad Request: not possible"
    assert excinfo.value.retryable is False
    assert _TOKEN not in str(excinfo.value)


@_every_call
@pytest.mark.parametrize("body", ["not json", "[1]"])
async def test_an_ok_status_without_a_json_object_is_retryable(http_recorder, method: str, call, body: str):
    http_recorder.responder = lambda request: httpx.Response(200, text=body)
    with pytest.raises(ChannelDeliveryError, match=f"{method} returned a body that is not a JSON object") as excinfo:
        await call()
    assert excinfo.value.retryable is True
    assert _TOKEN not in str(excinfo.value)


async def test_a_rate_limit_carries_the_wait_the_vendor_asks_for(http_recorder):
    http_recorder.responder = lambda request: httpx.Response(
        429,
        json={
            "ok": False,
            "error_code": 429,
            "description": "Too Many Requests: retry after 5",
            "parameters": {"retry_after": 5},
        },
    )
    with pytest.raises(ChannelDeliveryError, match="error_code=429") as excinfo:
        await send_chat_action(_TOKEN, 555, "typing")
    assert excinfo.value.retry_after == 5
    assert "description='Too Many Requests: retry after 5'" in str(excinfo.value)
    assert 'parameters={"retry_after":5}' in str(excinfo.value)


async def test_a_refusal_surfaces_the_vendors_parameters(http_recorder):
    http_recorder.responder = lambda request: httpx.Response(
        400,
        json={
            "ok": False,
            "error_code": 400,
            "description": "Bad Request: group migrated",
            "parameters": {"migrate_to_chat_id": -1001234567890},
        },
    )
    with pytest.raises(TelegramRefusedError) as excinfo:
        await send_chat_action(_TOKEN, 555, "typing")
    assert 'parameters={"migrate_to_chat_id":-1001234567890}' in str(excinfo.value)


async def test_a_refusal_with_no_json_body_carries_its_bounded_text(http_recorder):
    http_recorder.responder = lambda request: httpx.Response(403, text="<html>" + "x" * 2000 + "</html>")
    with pytest.raises(TelegramRefusedError, match="sendChatAction rejected") as excinfo:
        await send_chat_action(_TOKEN, 555, "typing")
    assert len(excinfo.value.description) == 500
    assert len(str(excinfo.value)) < 600


async def test_get_file_returns_the_path(http_recorder):
    http_recorder.responder = lambda request: httpx.Response(200, json={"ok": True, "result": {"file_path": "a/b.jpg"}})
    assert await get_file(_TOKEN, "file-1") == "a/b.jpg"
    assert json.loads(http_recorder.requests[0].content) == {"file_id": "file-1"}


async def test_get_file_with_no_path_is_a_refusal(http_recorder):
    http_recorder.responder = lambda request: httpx.Response(200, json={"ok": True, "result": {}})
    with pytest.raises(TelegramRefusedError, match="no file_path"):
        await get_file(_TOKEN, "file-1")


async def test_answer_callback_query_posts_exact_body(http_recorder):
    await answer_callback_query(_TOKEN, "cb-1")
    (request,) = http_recorder.requests
    assert request.method == "POST"
    assert str(request.url) == f"https://api.telegram.org/bot{_TOKEN}/answerCallbackQuery"
    assert json.loads(request.content) == {"callback_query_id": "cb-1"}


async def test_send_chat_action_posts_exact_body(http_recorder):
    await send_chat_action(_TOKEN, 555, "typing")
    (request,) = http_recorder.requests
    assert str(request.url) == f"https://api.telegram.org/bot{_TOKEN}/sendChatAction"
    assert json.loads(request.content) == {"chat_id": 555, "action": "typing"}


async def test_send_file_uploads_the_bytes_under_their_name_beside_the_fields(http_recorder):
    markup = {"inline_keyboard": [[{"text": "Yes", "callback_data": "0"}]]}
    data = await send_file(
        _TOKEN,
        "sendDocument",
        {"chat_id": "777", "caption": "Résumé", "reply_markup": markup},
        FilePart(field="document", filename="Résumé 1.docx", content=b"\x00\r\n\xff", mime_type="application/msword"),
        "notification media",
    )
    assert data["result"]["message_id"] == 42

    (request,) = http_recorder.requests
    assert request.method == "POST"
    assert str(request.url) == f"https://api.telegram.org/bot{_TOKEN}/sendDocument"
    assert 'filename="Résumé 1.docx"'.encode() in request.content
    parts = multipart_parts(request)
    assert set(parts) == {"chat_id", "caption", "reply_markup", "document"}
    assert parts["chat_id"].content == b"777"
    assert parts["caption"].content.decode() == "Résumé"
    # A form field is text, so an object rides it as its JSON.
    assert json.loads(parts["reply_markup"].content) == markup
    assert parts["document"].mime_type == "application/msword"
    assert parts["document"].content == b"\x00\r\n\xff"
