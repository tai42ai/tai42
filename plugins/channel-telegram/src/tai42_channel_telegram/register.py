"""Register the Telegram channel, its public routes, its connector's steps and the probe of its bots.

Loaded when the manifest's ``channel_modules`` lists ``tai42_channel_telegram.register``.
Importing the package ``__init__`` alone does NOT register (library use).
"""

from __future__ import annotations

from importlib import import_module

from tai42_contract.app import tai42_app
from tai42_kit.conversations.connection_probe import start_connection_probe

from tai42_channel_telegram.channel import TelegramChannel
from tai42_channel_telegram.channel_door import CHANNEL_NAME
from tai42_channel_telegram.connection_steps import TELEGRAM_CONNECTION_STEPS
from tai42_channel_telegram.connections import CONNECTOR_ID
from tai42_channel_telegram.correlation import redis_ctx
from tai42_channel_telegram.log_hygiene import register_telegram_log_redaction
from tai42_channel_telegram.probe import token_refusal
from tai42_channel_telegram.webhook_setup import webhook_secret

# A bot's token rides every Bot API URL and httpx logs the request line at INFO;
# mask it in httpx/httpcore log records before the first call goes out.
register_telegram_log_redaction()

# Loaded for their effect alone: each registers its routes.
import_module("tai42_channel_telegram.inbound")
import_module("tai42_channel_telegram.signup")

tai42_app.channels.register(CHANNEL_NAME, TelegramChannel())
tai42_app.connectors.register_connection_steps(CONNECTOR_ID, TELEGRAM_CONNECTION_STEPS)


@tai42_app.lifecycle.on_startup
async def _require_webhook_secret() -> None:
    """Refuse to start without the deployment's key: every door would refuse every update."""
    webhook_secret()


@tai42_app.lifecycle.on_post_swap
async def _probe_the_bots() -> None:
    start_connection_probe(CONNECTOR_ID, redis_ctx, token_refusal)
