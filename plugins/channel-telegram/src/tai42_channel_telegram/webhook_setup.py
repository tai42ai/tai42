"""Point a bot's webhook at one of this deployment's doors."""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.app import tai42_app
from tai42_kit.settings import require, require_secret

from tai42_channel_telegram.client import call_method
from tai42_channel_telegram.settings import telegram_settings

# Readable only while the plugin's modules import; the operator may remap the route base.
_MOUNT_BASE = tai42_app.http.mount_base()


def webhook_secret() -> str:
    """The deployment's key every bot's webhook echoes; unset or empty raises, naming the setting."""
    return require_secret(telegram_settings().webhook_secret, "the telegram channel", "CHANNEL_TELEGRAM_WEBHOOK_SECRET")


def public_base_url() -> str:
    """The deployment's public address; a deployment that declares none raises, naming the setting."""
    return require(tai42_app.http.public_base_url(), "the telegram channel", "TAI_PUBLIC_BASE_URL")


async def set_webhook(token: str, door: str, allowed_updates: Sequence[str], *, context: str) -> None:
    """Have Telegram post ``allowed_updates`` of the bot of ``token`` to the plugin's route ``door``.

    Idempotent. A failure raises as :func:`~tai42_channel_telegram.client.call_method` does.
    """
    payload = {
        "url": f"{public_base_url()}{_MOUNT_BASE}{door}",
        "secret_token": webhook_secret(),
        "allowed_updates": list(allowed_updates),
    }
    await call_method(token, "setWebhook", payload, context=context)
