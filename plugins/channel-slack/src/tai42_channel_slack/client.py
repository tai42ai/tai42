"""Outbound HTTP for the Slack channel: the kit's pooled ``HttpxClient`` and the Web API calls.

Every call carries the token it is handed, shares one pooled ``httpx.AsyncClient`` per event loop and is
budgeted by ``CHANNEL_SLACK_HTTP_TIMEOUT_SECONDS``. Slack answers HTTP 200 even for most Web API errors, so
a call's success is its JSON ``ok`` field. A call made as a :class:`~tai42_channel_slack.connection.SlackBot`
raises :class:`SlackCallError` on any failure, and one that refuses the bot's token is first written on the
bot's connection.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import SecretStr
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDeliveryError, ChannelInputError
from tai42_kit.clients.impl.http import HttpxClient

from tai42_channel_slack.connection import SlackBot, write_credential_refusal
from tai42_channel_slack.settings import slack_settings

logger = logging.getLogger(__name__)

# Slack's ``trigger_id`` lives 3 seconds and ``views.open`` spends it: the zone read before it takes
# at most the first of them, so the open keeps two.
_USER_TIME_ZONE_TIMEOUT_SECONDS = 1.0


class SlackCallError(ChannelDeliveryError):
    """A Web API call that failed; ``error`` is Slack's own error word, ``None`` where Slack gave none."""

    def __init__(self, message: str, *, error: str | None = None) -> None:
        """Build the error; ``error`` is Slack's word."""
        super().__init__(message)
        self.error = error


@dataclass(frozen=True)
class PostedMessage:
    """Where a message was posted: the conversation Slack's answer names, and the message's ``ts``."""

    channel: str
    ts: str


def slack_http() -> AbstractAsyncContextManager[httpx.AsyncClient]:
    """A pooled outbound client budgeted by ``CHANNEL_SLACK_HTTP_TIMEOUT_SECONDS``."""
    return tai42_app.clients.client_ctx(HttpxClient, timeout=slack_settings().http_timeout_seconds)


async def _request(
    method: str,
    token: SecretStr,
    *,
    payload: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
    within_seconds: float | None = None,
) -> dict[str, Any]:
    """One Web API call and Slack's JSON answer, ``ok`` or not.

    ``params`` makes it a GET, else it is a POST of ``payload``. A transport fault, no answer
    ``within_seconds``, a status other than 200 and a body that is no JSON object raise :class:`SlackCallError`.
    """
    url = f"{slack_settings().api_base_url}/{method}"
    headers = {"Authorization": f"Bearer {token.get_secret_value()}"}
    try:
        async with asyncio.timeout(within_seconds), slack_http() as client:
            if params is not None:
                response = await client.get(url, headers=headers, params=params)
            else:
                response = await client.post(url, headers=headers, json=payload)
    except TimeoutError as exc:
        raise SlackCallError(f"{method} gave no answer within {within_seconds} seconds") from exc
    except httpx.HTTPError as exc:
        raise SlackCallError(f"{method} transport failure: {exc}") from exc
    if response.status_code != 200:
        said = _response_detail(response)
        raise SlackCallError(f"{method} returned HTTP {response.status_code}{f': {said}' if said else ''}")
    try:
        body = response.json()
    except ValueError as exc:
        raise SlackCallError(f"{method} returned a non-JSON body") from exc
    if not isinstance(body, dict):
        raise SlackCallError(f"{method} returned a body that is no JSON object")
    return body


async def _call(
    bot: SlackBot,
    method: str,
    *,
    payload: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
    within_seconds: float | None = None,
) -> dict[str, Any]:
    """One Web API call as ``bot`` and its ``ok`` answer; a refusal of the token is written before the raise."""
    body = await _request(method, bot.token, payload=payload, params=params, within_seconds=within_seconds)
    if body.get("ok") is True:
        return body
    error = body.get("error")
    if isinstance(error, str):
        await write_credential_refusal(bot, error)
    raise SlackCallError(f"{method} failed: {_error_detail(body)}", error=error if isinstance(error, str) else None)


async def post_message(bot: SlackBot, target: str, text: str, blocks: list[dict[str, Any]]) -> PostedMessage:
    """Post one message by ``chat.postMessage``, drawn from ``blocks``.

    ``text`` is what a notification shows, and Slack reads no address or mention into it. An answer that
    names no conversation or no ``ts`` raises :class:`SlackCallError`.
    """
    body = await _call(
        bot, "chat.postMessage", payload={"channel": target, "text": text, "blocks": blocks, "parse": "none"}
    )
    return PostedMessage(
        channel=_answered("chat.postMessage", body, "channel"), ts=_answered("chat.postMessage", body, "ts")
    )


async def post_ephemeral(bot: SlackBot, channel: str, user: str, text: str, blocks: list[dict[str, Any]]) -> None:
    """Show ``user`` alone one message in ``channel``, by ``chat.postEphemeral``.

    It names no thread: Slack shows a thread's ephemeral message only in a thread someone replied in.
    """
    await _call(
        bot,
        "chat.postEphemeral",
        payload={"channel": channel, "user": user, "text": text, "blocks": blocks, "parse": "none"},
    )


async def add_reaction(bot: SlackBot, channel: str, ts: str, name: str) -> None:
    """Put the emoji ``name`` on the message ``ts`` of ``channel``, by ``reactions.add``.

    A name Slack does not take raises :class:`ChannelInputError` with Slack's error.
    """
    try:
        await _call(bot, "reactions.add", payload={"channel": channel, "name": name, "timestamp": ts})
    except SlackCallError as exc:
        if exc.error != "invalid_name":
            raise
        raise ChannelInputError(str(exc)) from exc


async def open_modal_view(bot: SlackBot, trigger_id: str, view: dict[str, Any]) -> str:
    """Open ``view`` by ``views.open`` and return the opened view's id."""
    body = await _call(bot, "views.open", payload={"trigger_id": trigger_id, "view": view})
    opened = body.get("view")
    return _answered("views.open", opened if isinstance(opened, dict) else {}, "id", named="view id")


async def update_modal_view(bot: SlackBot, view_id: str, view: dict[str, Any]) -> None:
    """Replace the open view ``view_id`` with ``view``, by ``views.update``."""
    await _call(bot, "views.update", payload={"view_id": view_id, "view": view})


async def user_time_zone(bot: SlackBot, user_id: str) -> str | None:
    """The IANA time zone of a person's Slack account, by one ``users.info``.

    ``None`` when the account names none, or when the app was never granted the ``users:read``
    scope, which is logged as the permission to approve. Any other failure, no answer within
    :data:`_USER_TIME_ZONE_TIMEOUT_SECONDS` among them, raises :class:`SlackCallError`.
    """
    try:
        body = await _call(bot, "users.info", params={"user": user_id}, within_seconds=_USER_TIME_ZONE_TIMEOUT_SECONDS)
    except SlackCallError as exc:
        if exc.error != "missing_scope":
            raise
        logger.error(  # noqa: TRY400 - the missing permission is the whole cause; a traceback adds nothing
            "slack users.info: the app lacks the 'users:read' scope, so a form's dates and times are read in the "
            "question's time zone and not in the person's own; add the scope to the Slack app and approve the app again"
        )
        return None
    return body["user"].get("tz") or None


async def file_info(bot: SlackBot, file_id: str) -> dict[str, Any]:
    """The file object Slack holds for ``file_id``, by ``files.info``."""
    body = await _call(bot, "files.info", params={"file": file_id})
    file = body.get("file")
    if not isinstance(file, dict):
        raise SlackCallError("files.info ok response carried no file")
    return file


async def auth_test(token: SecretStr) -> dict[str, Any]:
    """Slack's answer to ``auth.test`` for ``token``, ``ok`` or not."""
    return await _request("auth.test", token)


async def auth_revoke(token: SecretStr) -> dict[str, Any]:
    """Slack's answer to ``auth.revoke`` for ``token``, ``ok`` or not."""
    return await _request("auth.revoke", token)


def _answered(method: str, body: dict[str, Any], key: str, *, named: str | None = None) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value:
        raise SlackCallError(f"{method} ok response carried no {named or key}")
    return value


# Slack's Web API error object, in the vendor's documented field order.
_ERROR_FIELDS = ("error", "warning", "needed", "provided", "response_metadata")
_ERROR_TEXT_MAX_CHARS = 500


def _error_detail(body: dict[str, Any]) -> str:
    """Slack's full documented error fields from a refusal's body, in one deterministic format.

    Each present field renders as a ``name=<render>`` token in Slack's fixed order —
    ``repr(value)`` for a scalar, compact sorted JSON for ``response_metadata`` —
    joined by one space and bounded to 500 chars. ``response_metadata`` carries the
    per-field validation ``messages`` a scope or block error reports.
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


def _response_detail(response: httpx.Response) -> str:
    """Slack's error fields where ``response``'s body holds any, else its raw text, bounded; empty for no text."""
    try:
        body = response.json()
    except ValueError:
        body = None
    fields = _error_detail(body) if isinstance(body, dict) else ""
    return fields or response.text.strip()[:_ERROR_TEXT_MAX_CHARS]
