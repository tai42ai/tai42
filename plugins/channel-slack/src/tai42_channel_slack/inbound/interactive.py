"""The Slack interactivity door — ``POST /interactive``.

Public and signature-authenticated over the exact raw FORM-ENCODED body (the JSON rides the ``payload``
field). It verifies the request, finds the bot that serves it and hands it to the act it names: a button of
a message, an act on an open form (a ``block_actions``), or a form's Submit (a ``view_submission``).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app

from tai42_channel_slack.blocks import is_option_tap
from tai42_channel_slack.channel_door import CHANNEL_DOOR_NAME, CHANNEL_NAME
from tai42_channel_slack.connection import SlackBot, bot_for_workspace
from tai42_channel_slack.correlation import get_view
from tai42_channel_slack.form_blocks import FIELD_ACTION_ID
from tai42_channel_slack.forms import BACK_ACTION_ID, FORM_OPEN_ACTION_ID, FORM_SUBMIT_CALLBACK_ID
from tai42_channel_slack.inbound.form_acts import back_pressed, field_changed
from tai42_channel_slack.inbound.form_open import open_form
from tai42_channel_slack.inbound.form_paint import gone
from tai42_channel_slack.inbound.form_submit import form_submitted
from tai42_channel_slack.inbound.option_tap import option_tapped
from tai42_channel_slack.inbound.verification import InboundRejectedError, read_verified_body

tai42_app.channels.declare_door(CHANNEL_NAME, __name__)

logger = logging.getLogger(__name__)


@tai42_app.http.custom_route(
    "/interactive",
    door=CHANNEL_DOOR_NAME,
    methods=["POST"],
    summary="Slack interactivity door (Block Kit form modals, signature-authenticated)",
    tags=["channels"],
    response_model=None,
    no_body_reason="Slack interactivity webhook: vendor ack",
)
async def slack_interactive(request: Request) -> Response:
    """Receive a Slack interactivity POST, verify it, and act on it.

    Same transport auth as the events door: a bounded raw-body read, then the v0
    HMAC over those exact bytes (fail CLOSED; a missing signing secret a logged
    500). A payload of another type, and one whose workspace has no served
    connection, is acked 200 and dropped (Slack needs a 2xx).
    """
    try:
        raw = await read_verified_body(request)
    except InboundRejectedError as rejected:
        return rejected.response

    payload = _parse_interactive_payload(raw)
    if payload is None:
        return JSONResponse({"error": "body must carry a JSON payload field"}, status_code=400)
    if payload.get("type") == "block_actions":
        return await _handle_block_actions(payload)
    if payload.get("type") == "view_submission":
        return await _handle_view_submission(payload)
    return JSONResponse({"status": "ignored"})


def _parse_interactive_payload(raw: bytes) -> dict[str, Any] | None:
    """The JSON object in the ``payload`` field of a form-encoded interactivity body.

    ``None`` for a body that carries no decodable JSON object.
    """
    try:
        fields = parse_qs(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return None
    values = fields.get("payload")
    if not values:
        return None
    try:
        payload = json.loads(values[0])
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


async def _handle_block_actions(payload: dict[str, Any]) -> Response:
    """Hand one ``block_actions`` to its act, as the bot of the workspace the app is installed on."""
    team = payload.get("team")
    if team is None:
        logger.warning("slack interactive: a block_actions payload names no workspace; dropped")
        return JSONResponse({"status": "ignored"})
    bot = await bot_for_workspace(team["id"])
    act = _act_of(payload["actions"][0]["action_id"])
    if bot is None or act is None:
        return JSONResponse({"status": "ignored"})
    return await act(bot, payload)


def _act_of(action_id: str) -> Callable[[SlackBot, Mapping[str, Any]], Awaitable[Response]] | None:
    """The act ``action_id`` names; ``None`` for one that submits nothing, as a link button's."""
    if action_id == FORM_OPEN_ACTION_ID:
        return open_form
    if action_id == FIELD_ACTION_ID:
        return field_changed
    if action_id == BACK_ACTION_ID:
        return back_pressed
    if is_option_tap(action_id):
        return option_tapped
    return None


async def _handle_view_submission(payload: dict[str, Any]) -> Response:
    """Hand a form's Submit on, as the bot of the workspace its view was opened under.

    The payload's own ``team`` is the workspace of the person, which in a shared channel may hold no
    connection. A view whose record is gone has no question left, and draws so.
    """
    view = payload["view"]
    if view.get("callback_id") != FORM_SUBMIT_CALLBACK_ID:
        return JSONResponse({"status": "ignored"})
    record = await get_view(view["id"])
    if record is None:
        team = payload.get("team")
        over = await gone(None if team is None else team["id"], view)
        return JSONResponse({"response_action": "update", "view": over.modal})
    bot = await bot_for_workspace(record.workspace_id)
    if bot is None:
        return JSONResponse({"status": "ignored"})
    return await form_submitted(bot, payload)
