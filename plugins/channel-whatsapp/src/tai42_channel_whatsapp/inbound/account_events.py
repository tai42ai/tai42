"""Account events: Meta's word that a messaging account is out of use, written on its connections."""

from __future__ import annotations

import logging
from typing import Any

from tai42_contract.app import tai42_app

from tai42_channel_whatsapp.connection import CONNECTOR_ID
from tai42_channel_whatsapp.inbound.envelope import WebhookValue
from tai42_channel_whatsapp.settings import whatsapp_settings

logger = logging.getLogger(__name__)

#: The webhook field Meta sends a messaging account's events under.
ACCOUNT_UPDATE_FIELD = "account_update"


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _out_of_use_text(value: dict[str, Any]) -> str | None:
    """What an account event that takes the account out of use says on its connections; ``None`` for any other.

    An app's removal counts only where the app removed is this deployment's.
    """
    event = value.get("event")
    if event == "PARTNER_APP_UNINSTALLED":
        app_id = whatsapp_settings().app_id
        if app_id is not None and _object(value.get("waba_info")).get("partner_app_id") == app_id:
            return "WhatsApp reported PARTNER_APP_UNINSTALLED: the business removed the app from this account."
    elif event == "DISABLED_UPDATE" and _object(value.get("ban_info")).get("waba_ban_state") == "DISABLE":
        return "WhatsApp reported DISABLED_UPDATE: this WhatsApp Business account is disabled."
    return None


async def handle_account_event(event: WebhookValue) -> None:
    """Write an event that takes a messaging account out of use on each of its connections not revoked.

    The account is the one the event names in ``waba_info``, else its webhook entry's. Any other
    event changes nothing.
    """
    text = _out_of_use_text(event.value)
    if text is None:
        logger.debug("whatsapp account event %r ignored", event.value.get("event"))
        return
    waba_id = _object(event.value.get("waba_info")).get("waba_id") or event.account_id
    for connection in await tai42_app.connectors.list_connections(CONNECTOR_ID):
        if connection.state != "revoked" and connection.details["waba_id"] == waba_id:
            await tai42_app.connectors.write_error(connection.connection_id, text)
