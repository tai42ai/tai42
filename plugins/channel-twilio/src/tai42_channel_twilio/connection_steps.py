"""What the plugin does as a Twilio number's connection is made and let go of."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Literal

from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.steps import Account, ConnectionSteps, StepRefusal
from tai42_kit.interactions import media_ingest_own_checked

from tai42_channel_twilio.connection import TwilioConnectionOwn

# What a person types between a number's digits and Twilio never writes in an address.
_TYPED_SEPARATORS = str.maketrans("", "", " -.()")

# The addresses Twilio writes: a number with its country code, over SMS or WhatsApp, or an SMS short code.
_TWILIO_ADDRESS = re.compile(r"(whatsapp:)?\+[1-9][0-9]{6,14}|[0-9]{3,6}")


async def _verify(_way: str, fields: Mapping[str, SecretStr]) -> Account:
    """The number as Twilio writes it in a message's ``To``, a ``whatsapp:`` prefix kept, and its account.

    Any other form is refused: the door would look the number up by an address Twilio never sends.
    Twilio is not asked: a credential it refuses shows at the first send or the probe's read.
    """
    number = fields["from_number"].get_secret_value().translate(_TYPED_SEPARATORS)
    if number.lower().startswith("whatsapp:"):
        number = number.lower()
    if _TWILIO_ADDRESS.fullmatch(number) is None:
        raise StepRefusal("Enter the number with + and its country code, as +15550001111 or whatsapp:+15550001111.")
    return Account(
        identity=number,
        details={"account_sid": fields["account_sid"].get_secret_value()},
    )


async def _revoke(_connection: ConnectionRecord) -> Literal["skipped"]:
    """Revoke nothing: the auth token is the whole Twilio account's, so it stays its holder's to rotate."""
    return "skipped"


def _check_settings(settings: TwilioConnectionOwn) -> None:
    """Refuse media values that, over the installation's, break a rule of the media settings."""
    media_ingest_own_checked(settings.media)


TWILIO_CONNECTION_STEPS = ConnectionSteps(
    verify=_verify,
    revoke=_revoke,
    connection_settings=TwilioConnectionOwn,
    check_connection_settings=_check_settings,
)
