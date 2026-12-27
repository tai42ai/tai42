"""Self-register the Telegram channel, its inbound route, and the setWebhook hook.

Loaded when the manifest's ``channel_modules`` lists ``tai42_channel_telegram.register``.
Importing this module registers :class:`TelegramChannel` under ``"telegram"``,
imports :mod:`tai42_channel_telegram.inbound` (registering the
``POST /api/channels/telegram/inbound`` route), registers the bot-token mask with
the kit's transport-log redaction, and hooks ``setWebhook``
at startup. Importing the package ``__init__`` alone does NOT register (library use).
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_kit.settings import NotConfiguredError, require, require_secret

import tai42_channel_telegram.inbound  # noqa: F401  (import registers the inbound route)
from tai42_channel_telegram.channel import TelegramChannel
from tai42_channel_telegram.channel_door import CHANNEL_NAME
from tai42_channel_telegram.client import call_method
from tai42_channel_telegram.log_hygiene import register_telegram_log_redaction
from tai42_channel_telegram.settings import telegram_settings

# The bot token rides every Bot API URL and httpx logs the request line at INFO;
# mask it in httpx/httpcore log records before the first send (setWebhook) fires.
register_telegram_log_redaction()

# Captured at import — where the mount binding is live — so setWebhook points at the
# inbound door's ACTUAL mount, following an operator remap of the route base.
_INBOUND_MOUNT_BASE = tai42_app.http.mount_base()

tai42_app.channels.register(CHANNEL_NAME, TelegramChannel())


@tai42_app.lifecycle.on_startup
async def _register_telegram_webhook() -> None:
    """Point the bot's webhook at this deployment's inbound door.

    Raises loudly on any failure — a manifest-named channel that cannot receive
    replies must abort startup. ``setWebhook`` is idempotent, and it disables
    ``getUpdates`` polling for this token (mutually exclusive by API design).
    """
    settings = telegram_settings()
    token = require_secret(settings.bot_token, "the telegram channel", "CHANNEL_TELEGRAM_BOT_TOKEN")
    secret = require_secret(settings.webhook_secret, "the telegram channel", "CHANNEL_TELEGRAM_WEBHOOK_SECRET")
    base = require(tai42_app.http.public_base_url(), "the telegram channel", "TAI_PUBLIC_BASE_URL")
    # No default recipient AND an empty allowlist can never deliver — abort startup.
    if settings.default_recipient is None and not settings.allowed_recipients:
        raise NotConfiguredError(
            "the telegram channel is not configured: set CHANNEL_TELEGRAM_DEFAULT_RECIPIENT "
            "and/or CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS"
        )

    payload = {
        "url": f"{base}{_INBOUND_MOUNT_BASE}/inbound",
        "secret_token": secret,
        # Typed replies arrive as messages; inline-keyboard option taps (select /
        # suggested-reply asks, notify options) arrive as callback queries.
        "allowed_updates": ["message", "callback_query"],
    }
    await call_method(token, "setWebhook", payload, context="startup webhook registration")
