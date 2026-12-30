"""The sign-up way's public routes: the page, the status the page reads, and the manager bot's door."""

from __future__ import annotations

import logging
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel
from redis.exceptions import RedisError
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from tai42_contract.app import DeclaredRouteMetadata, tai42_app
from tai42_contract.channels import ChannelDeliveryError
from tai42_kit.settings import NotConfiguredError

from tai42_channel_telegram.channel_door import CHANNEL_DOOR_NAME, CHANNEL_NAME
from tai42_channel_telegram.client import TelegramRefusedError
from tai42_channel_telegram.manager_bot import ready_manager_bot, write_in_chat
from tai42_channel_telegram.signup_page import (
    SIGNUP_PAGE_HEADERS,
    render_connect_page,
    render_reconnect_page,
    render_refused_page,
)
from tai42_channel_telegram.signup_store import open_ticket, read_ticket, record_created_bot, start_in_chat
from tai42_channel_telegram.webhook import ignored, read_update, verify_webhook_secret
from tai42_channel_telegram.webhook_setup import public_base_url

tai42_app.channels.declare_door(CHANNEL_NAME, __name__)

logger = logging.getLogger(__name__)

_CREATE_KEYBOARD = {
    "keyboard": [[{"text": "Create my bot", "request_managed_bot": {"request_id": 1}}]],
    "one_time_keyboard": True,
    "resize_keyboard": True,
}


class SignupStatus(BaseModel):
    """How far a sign-up has come, and the created bot's username."""

    step: Literal["opened", "started", "created"]
    username: str | None = None


class ManagerAck(BaseModel):
    """Whether the manager bot's door had a use for the update."""

    status: Literal["accepted", "ignored"]


@tai42_app.http.custom_route(
    "/signup",
    door=CHANNEL_DOOR_NAME,
    methods=["GET"],
    summary="Serve the Telegram sign-up page",
    tags=["channels"],
    response_model=None,
    no_body_reason="Sign-up HTML page: text/html document, not a JSON body",
    success_media_types={"GET": ("text/html",)},
)
async def signup_page(request: Request) -> Response:
    """Ready the manager bot, mint a ticket and draw the page of the connect or the reconnect."""
    return HTMLResponse(await _drawn_page(request), headers=SIGNUP_PAGE_HEADERS)


async def _drawn_page(request: Request) -> str:
    if not request.query_params.get("state"):
        logger.warning("telegram sign-up page opened with no flow state")
        return render_refused_page()
    try:
        manager_username = await ready_manager_bot()
        ticket = await open_ticket(manager_username)
    except (ChannelDeliveryError, NotConfiguredError, RedisError):
        logger.exception("telegram sign-up page cannot run")
        return render_refused_page()
    callback_path = tai42_app.http.hosted_ui().oauth_callback_path
    if request.query_params.get("operation") == "reconnect":
        return render_reconnect_page(ticket, callback_path)
    return render_connect_page(manager_username, ticket, callback_path)


@tai42_app.http.custom_route(
    "/signup/status/{ticket}",
    door=CHANNEL_DOOR_NAME,
    methods=["GET"],
    summary="Read how far a Telegram sign-up has come",
    tags=["channels"],
    response_model=SignupStatus,
    declared=DeclaredRouteMetadata(reload_gated=False, reads_body=False, error_statuses=(404,), success_status=200),
)
async def signup_status(request: Request) -> Response:
    """The step the ticket's chat has reached; 404 once the ticket is gone."""
    headers = {"Cache-Control": "no-store"}
    ticket = await read_ticket(request.path_params["ticket"])
    if ticket is None:
        return JSONResponse({"error": "the link expired"}, status_code=404, headers=headers)
    if ticket.bot_id is not None:
        status = SignupStatus(step="created", username=ticket.username)
    else:
        status = SignupStatus(step="opened" if ticket.chat_id is None else "started")
    return JSONResponse({"data": status.model_dump(exclude_none=True)}, headers=headers)


@tai42_app.http.custom_route(
    "/manager",
    door=CHANNEL_DOOR_NAME,
    methods=["POST"],
    summary="Telegram manager bot webhook",
    tags=["channels"],
    response_model=ManagerAck,
)
async def manager(request: Request) -> Response:
    """Take a sign-up on by what its chat with the manager bot says: opened with a ticket, or a bot created."""
    denied = verify_webhook_secret(request)
    if denied is not None:
        return denied
    update = await read_update(request)
    if isinstance(update, JSONResponse):
        return update
    message = update.get("message")
    if not isinstance(message, dict) or not await _took_step(message):
        logger.info("telegram manager bot: update %s has no use here", update.get("update_id"))
        return ignored()
    return JSONResponse({"data": ManagerAck(status="accepted").model_dump()})


async def _took_step(message: dict[str, Any]) -> bool:
    """Write the step ``message`` makes and answer it in the chat; ``False`` where it makes none."""
    chat_id = message["chat"]["id"]
    created = message.get("managed_bot_created")
    if created is not None:
        bot = created["bot"]
        if not await record_created_bot(chat_id, str(bot["id"]), bot["username"]):
            return False
        text = f"Your bot @{bot['username']} is created. Back in your browser, the connect finishes by itself."
        await _reply(chat_id, text, {"remove_keyboard": True})
        return True
    command, _, ticket = message.get("text", "").partition(" ")
    if command != "/start" or not ticket or not await start_in_chat(ticket, chat_id):
        return False
    host = urlsplit(public_base_url()).hostname
    await _reply(
        chat_id,
        f"Tap the button to create your bot. It connects to {host} when Telegram confirms it.",
        _CREATE_KEYBOARD,
    )
    return True


async def _reply(chat_id: int, text: str, reply_markup: dict[str, Any]) -> None:
    """Write in the chat; a transient failure raises, so Telegram's repeat of the update sends it again."""
    try:
        await write_in_chat(chat_id, text, reply_markup)
    except TelegramRefusedError:
        # The step is written, and the same reply cannot succeed on a repeat.
        logger.exception("telegram manager bot: the reply in chat %s was refused", chat_id)
