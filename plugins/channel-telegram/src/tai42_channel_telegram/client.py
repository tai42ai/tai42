"""Outbound HTTP to the Telegram Bot API.

One pooled ``httpx.AsyncClient`` (the kit's ``HttpxClient`` via
``tai42_app.clients.client_ctx``) serves every call, pooled per event loop + timeout;
``trust_env=False`` ignores ambient proxy env vars. Each call takes the bot token it is
made under. The request URL embeds that token and never appears in error text.
"""

from __future__ import annotations

import json
from contextlib import AbstractAsyncContextManager
from typing import Any, NamedTuple

import httpx
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDeliveryError, ChannelInputError
from tai42_kit.clients.impl.http import HttpxClient
from tai42_kit.net.transient_http import is_transient_status

from tai42_channel_telegram.settings import telegram_settings


def telegram_http() -> AbstractAsyncContextManager[httpx.AsyncClient]:
    """A pooled outbound client budgeted by ``CHANNEL_TELEGRAM_HTTP_TIMEOUT_SECONDS``."""
    return tai42_app.clients.client_ctx(HttpxClient, timeout=telegram_settings().http_timeout_seconds)


class TelegramRefusedError(ChannelDeliveryError):
    """The Bot API refused a call for good: the same call again cannot succeed.

    ``description`` is the vendor's text alone; the message adds the method, the context and
    the vendor's whole error object.
    """

    def __init__(self, message: str, *, description: str) -> None:
        """Build the refusal from the full ``message`` and the vendor's own ``description``."""
        super().__init__(message, retryable=False)
        self.description = description


class FilePart(NamedTuple):
    """The file of one upload: the form ``field`` the method reads it from, its name, bytes and MIME type."""

    field: str
    filename: str
    content: bytes
    mime_type: str


# The Bot API's error object, in the vendor's documented field order.
_ERROR_FIELDS = ("error_code", "description", "parameters")
_ERROR_TEXT_MAX_CHARS = 500


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    """The response's JSON object, or ``None`` for a body that is not one."""
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _error_detail(body: dict[str, Any]) -> str:
    """The Bot API's documented error object as bounded ``name=<render>`` tokens.

    ``repr(value)`` for a scalar, compact sorted JSON for ``parameters``, which carries
    ``retry_after`` / ``migrate_to_chat_id``.
    """
    tokens: list[str] = []
    for name in _ERROR_FIELDS:
        if name not in body:
            continue
        value = body[name]
        if isinstance(value, (list, dict)):
            render = json.dumps(value, sort_keys=True, separators=(",", ":"))
        else:
            render = repr(value)
        tokens.append(f"{name}={render}")
    return " ".join(tokens)[:_ERROR_TEXT_MAX_CHARS]


def _retry_after(body: dict[str, Any]) -> float | None:
    """The seconds a rate-limited answer asks the caller to wait (``parameters.retry_after``)."""
    parameters = body.get("parameters")
    seconds = parameters.get("retry_after") if isinstance(parameters, dict) else None
    return float(seconds) if isinstance(seconds, int) else None


def _answered(response: httpx.Response, method: str, context: str) -> dict[str, Any]:
    """The ``ok: true`` body of ``response``, or the raise its class asks for.

    A 5xx, a 408, a 429 and a 200 whose body is not a JSON object are transient: a retryable
    :class:`~tai42_contract.channels.ChannelDeliveryError`. Any other non-200 status and an
    ``ok`` false are permanent: :class:`TelegramRefusedError`. Telegram answers its error
    object on an HTTP-error status too, so the body is read whatever the status.
    """
    body = _json_object(response)
    if response.status_code == 200 and body is None:
        raise ChannelDeliveryError(
            f"telegram {method} returned a body that is not a JSON object for {context}", retryable=True
        )
    if response.status_code == 200 and body is not None and body.get("ok"):
        return body
    detail = response.text[:_ERROR_TEXT_MAX_CHARS] if body is None else _error_detail(body)
    message = f"telegram {method} rejected {context}: {detail}"
    if is_transient_status(response.status_code):
        raise ChannelDeliveryError(message, retryable=True, retry_after=_retry_after(body or {}))
    description = body.get("description") if body is not None else None
    raise TelegramRefusedError(message, description=description if isinstance(description, str) else detail)


async def _post(token: str, method: str, context: str, **body: Any) -> dict[str, Any]:
    """POST one Bot API ``method`` with httpx's ``body`` arguments; a transport fault is transient."""
    try:
        async with telegram_http() as client:
            response = await client.post(f"{telegram_settings().api_base_url}/bot{token}/{method}", **body)
    except httpx.HTTPError as exc:
        raise ChannelDeliveryError(
            f"telegram {method} failed for {context}: {type(exc).__name__}: {exc}", retryable=True
        ) from exc
    return _answered(response, method, context)


async def call_method(token: str, method: str, payload: dict[str, Any], *, context: str) -> dict[str, Any]:
    """POST ``payload`` as JSON to one Bot API ``method`` and return its ``ok: true`` body.

    A permanent refusal raises :class:`TelegramRefusedError`; a transient answer or a
    transport fault a retryable :class:`~tai42_contract.channels.ChannelDeliveryError`.
    """
    return await _post(token, method, context, json=payload)


async def send_file(
    token: str, method: str, payload: dict[str, Any], file_part: FilePart, context: str
) -> dict[str, Any]:
    """Upload ``file_part`` to one Bot API ``method``, ``payload`` the form fields beside it.

    The answer is read as :func:`call_method` reads it. A form field is text, so an object
    (``reply_markup``) rides as its JSON.
    """
    fields = {name: json.dumps(value) if isinstance(value, (dict, list)) else value for name, value in payload.items()}
    files = {file_part.field: (file_part.filename, file_part.content, file_part.mime_type)}
    return await _post(token, method, context, data=fields, files=files)


async def get_file(token: str, file_id: str) -> str:
    """Resolve a Telegram ``file_id`` to its temporary ``file_path`` via ``getFile``.

    An answer with no ``file_path`` is a refusal as any other: the same ``file_id`` cannot succeed.
    """
    context = f"file {file_id}"
    data = await call_method(token, "getFile", {"file_id": file_id}, context=context)
    result = data.get("result")
    file_path = result.get("file_path") if isinstance(result, dict) else None
    if not isinstance(file_path, str) or not file_path:
        message = f"telegram getFile returned no file_path for {context}"
        raise TelegramRefusedError(message, description=message)
    return file_path


async def send_chat_action(token: str, chat_id: int, action: str) -> None:
    """Show ``chat_id`` a status indicator (``sendChatAction``); a failure raises as :func:`call_method` does."""
    await call_method(token, "sendChatAction", {"chat_id": chat_id, "action": action}, context=f"chat {chat_id}")


# The descriptions of the Bot API's refusals of an emoji itself: one Telegram does not take as a
# reaction, and a text that is no emoji reaction at all.
_EMOJI_REFUSALS = frozenset({"Bad Request: REACTION_INVALID", "Bad Request: invalid reaction type specified"})


async def set_message_reaction(token: str, chat_id: int, message_id: int, emoji: str) -> None:
    """Put ``emoji`` on the message ``message_id`` of ``chat_id`` as the bot's reaction (``setMessageReaction``).

    An emoji Telegram refuses raises :class:`~tai42_contract.channels.ChannelInputError` with its
    ``description``; any other failure raises as :func:`call_method` does.
    """
    payload = {"chat_id": chat_id, "message_id": message_id, "reaction": [{"type": "emoji", "emoji": emoji}]}
    try:
        await call_method(token, "setMessageReaction", payload, context=f"message {message_id} of chat {chat_id}")
    except TelegramRefusedError as exc:
        if exc.description in _EMOJI_REFUSALS:
            raise ChannelInputError(f"telegram refused the emoji {emoji!r}: {exc.description}") from exc
        raise


async def answer_callback_query(token: str, callback_query_id: str) -> None:
    """Stop a tapped inline button's loading spinner (``answerCallbackQuery``).

    A failure raises as :func:`call_method` does.
    """
    await call_method(
        token,
        "answerCallbackQuery",
        {"callback_query_id": callback_query_id},
        context=f"callback {callback_query_id}",
    )
