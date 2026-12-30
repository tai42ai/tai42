"""The probe's read of one bot: does Telegram still take its token?"""

from __future__ import annotations

from tai42_contract.connectors.models import ResolvedConnection

from tai42_channel_telegram.client import TelegramRefusedError, call_method
from tai42_channel_telegram.connections import BOT_TOKEN_FIELD


async def token_refusal(connection: ResolvedConnection) -> str | None:
    """Telegram's words where it refuses the token of ``connection``, else ``None``.

    ``getMe`` takes no argument, so a permanent refusal can only be the token's. Any other failure raises.
    """
    token = connection.credential.fields[BOT_TOKEN_FIELD].get_secret_value()
    try:
        await call_method(token, "getMe", {}, context=f"connection {connection.id}")
    except TelegramRefusedError as exc:
        return exc.description
    return None
