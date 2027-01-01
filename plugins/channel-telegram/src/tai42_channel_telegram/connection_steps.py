"""What the plugin does as a bot's connection is made and let go of."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Literal

from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.steps import Account, ConnectionSteps, ExternalCredential, StepRefusal
from tai42_kit.interactions import media_ingest_own_checked

from tai42_channel_telegram.client import TelegramRefusedError, call_method
from tai42_channel_telegram.connections import BOT_TOKEN_FIELD, TelegramConnectionOwn
from tai42_channel_telegram.manager_bot import managed_bot_token
from tai42_channel_telegram.signup_page import NOT_FINISHED
from tai42_channel_telegram.signup_store import read_ticket
from tai42_channel_telegram.webhook_setup import set_webhook


@contextmanager
def _refusing_as_telegram() -> Iterator[None]:
    """Telegram's permanent refusal of a call refuses the act, in Telegram's words."""
    try:
        yield
    except TelegramRefusedError as exc:
        raise StepRefusal(exc.description) from exc


def _token(connection: ConnectionRecord) -> str:
    return connection.config_values[BOT_TOKEN_FIELD].get_secret_value()


async def verify(way: str, fields: Mapping[str, SecretStr]) -> Account:  # noqa: ARG001 - a step is told the way; a bot has one way to paste
    """The bot a pasted token is of, as Telegram names it."""
    with _refusing_as_telegram():
        answer = await call_method(fields[BOT_TOKEN_FIELD].get_secret_value(), "getMe", {}, context="the pasted token")
    bot = answer["result"]
    return Account(identity=str(bot["id"]), details={"username": bot["username"]})


async def exchange(
    code: str,
    extras: Mapping[str, str],  # noqa: ARG001 - the step's parameter; the ticket holds what a bot's page brought
    values: Mapping[str, SecretStr],  # noqa: ARG001 - the step's parameter; a created bot needs no field typed
    account: Account | None,
) -> ExternalCredential:
    """The token of the bot created under the ticket ``code``; at a reconnect, of the record's own bot."""
    ticket = await read_ticket(code)
    if ticket is None:
        raise StepRefusal(NOT_FINISHED)
    if account is None:
        if ticket.bot_id is None or ticket.username is None:
            raise StepRefusal(NOT_FINISHED)
        account = Account(identity=ticket.bot_id, details={"username": ticket.username})
    if account.identity is None:
        raise RuntimeError("the connection's record names no bot")
    with _refusing_as_telegram():
        token = await managed_bot_token(account.identity)
    return ExternalCredential(fields={BOT_TOKEN_FIELD: token}, account=account)


async def after_connect(connection: ConnectionRecord) -> None:
    """Have Telegram post the bot's updates to the bot's own door."""
    bot_id = connection.account_identity
    with _refusing_as_telegram():
        await set_webhook(
            _token(connection),
            f"/inbound/{bot_id}",
            ["message", "callback_query", "message_reaction"],
            context=f"bot {bot_id}",
        )


async def revoke(connection: ConnectionRecord) -> Literal["skipped"]:
    """Remove the bot's webhook. The token stays live: Telegram gives a bot no call that ends it."""
    await call_method(_token(connection), "deleteWebhook", {}, context=f"bot {connection.account_identity}")
    return "skipped"


def check_connection_settings(own: TelegramConnectionOwn) -> None:
    """Hold a bot's own media settings, laid over the installation's, to the rules of the media settings."""
    media_ingest_own_checked(own.media)


TELEGRAM_CONNECTION_STEPS = ConnectionSteps(
    verify=verify,
    exchange=exchange,
    after_connect=after_connect,
    revoke=revoke,
    connection_settings=TelegramConnectionOwn,
    check_connection_settings=check_connection_settings,
)
