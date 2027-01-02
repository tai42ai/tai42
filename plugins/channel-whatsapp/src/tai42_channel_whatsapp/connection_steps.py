"""What the plugin does as a number's connection is made and let go of, and what the number may set for itself.

Each call to Meta carries the token of the connection being made, which is not written yet: a refusal
refuses the connect and is written on no connection.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import SecretStr
from tai42_contract.channels import ChannelDeliveryError
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.steps import Account, ConnectionSteps, ExternalCredential, StepRefusal
from tai42_kit.interactions import media_ingest_own_checked

from tai42_channel_whatsapp.connection import WhatsAppConnectionOwn
from tai42_channel_whatsapp.deployment import door_address
from tai42_channel_whatsapp.graph import GraphRefusedError, send_request
from tai42_channel_whatsapp.provisioning import provision_flow_encryption
from tai42_channel_whatsapp.settings import require_delivery_secret, require_delivery_setting, whatsapp_settings


@contextmanager
def _refusing() -> Iterator[None]:
    """Raise a hard failure of the block as the step's refusal: Meta's text, or the setting that is unset.

    A failure a later try may pass (a transport fault, a 5xx, a rate limit) says nothing of what the
    person gave and propagates.
    """
    try:
        yield
    except ChannelDeliveryError as failure:
        if failure.retryable:
            raise
        text = failure.vendor_text if isinstance(failure, GraphRefusedError) else str(failure)
        raise StepRefusal(text) from failure


async def _account(phone_number_id: str, waba_id: str, access_token: SecretStr) -> Account:
    """The number as Meta reads it back under ``access_token``; one in use in the WhatsApp Business app is refused."""
    response = await send_request(
        f"{whatsapp_settings().api_base_url}/{phone_number_id}",
        asked="the number's read",
        access_token=access_token,
        method="get",
        params={"fields": "id,display_phone_number,is_on_biz_app"},
    )
    number: dict[str, Any] = response.json()
    if number.get("is_on_biz_app"):
        raise StepRefusal(
            f"{number.get('display_phone_number') or phone_number_id}: this number is still in use in the WhatsApp "
            "Business app. Take it out of the app first — back up its chats before: Meta deletes them with the "
            "account there — or use another number."
        )
    return Account(
        identity=phone_number_id,
        details={"waba_id": waba_id, "display_phone_number": number["display_phone_number"]},
    )


async def verify(way: str, fields: Mapping[str, SecretStr]) -> Account:  # noqa: ARG001 - a step is told the way; the pasted fields say all
    """The number the pasted values name, read with the pasted token."""
    with _refusing():
        return await _account(
            fields["phone_number_id"].get_secret_value(), fields["waba_id"].get_secret_value(), fields["access_token"]
        )


async def exchange(
    code: str,
    extras: Mapping[str, str],
    values: Mapping[str, SecretStr],  # noqa: ARG001 - the step's parameter; the signup's code and extras say all
    account: Account | None,
) -> ExternalCredential:
    """The access token the sign-up's ``code`` is exchanged for, and the number read with it.

    At a reconnect the number is the connection's own, ``account``, whatever number was picked. At a
    connect it is the one the sign-up page named, refused where the page names no number, or not
    exactly one messaging account: which of several the number belongs to is unknown.
    """
    if account is None:
        phone_number_id = extras.get("phone_number_id")
        waba_ids = [waba_id for waba_id in extras.get("messaging_account_ids", "").split(",") if waba_id]
        if not phone_number_id or len(waba_ids) != 1:
            raise StepRefusal(
                "The sign-up did not hand back one number and its one messaging account. Connect the number by "
                "entering its values yourself."
            )
        account = Account(identity=phone_number_id, details={"waba_id": waba_ids[0]})
    if account.identity is None:
        raise RuntimeError("the connection's record names no number")
    settings = whatsapp_settings()
    with _refusing():
        response = await send_request(
            f"{settings.api_base_url}/oauth/access_token",
            asked="the sign-up code's exchange",
            access_token=None,
            method="get",
            params={
                "client_id": require_delivery_setting(settings.app_id, "CHANNEL_WHATSAPP_APP_ID"),
                "client_secret": require_delivery_secret(settings.app_secret, "CHANNEL_WHATSAPP_APP_SECRET"),
                "code": code,
            },
        )
        grant: dict[str, Any] = response.json()
        access_token = SecretStr(grant["access_token"])
        expires_in = grant.get("expires_in")
        return ExternalCredential(
            fields={"access_token": access_token},
            expires_at=None if expires_in is None else datetime.now(UTC) + timedelta(seconds=expires_in),
            account=await _account(account.identity, account.details["waba_id"], access_token),
        )


async def after_connect(connection: ConnectionRecord) -> None:
    """Set the number up at Meta: its account's webhooks to this deployment, its registration, the forms key.

    Every act is idempotent. Meta takes the forms key on a registered number alone, so it comes last.
    """
    settings = whatsapp_settings()
    phone_number_id = connection.account_identity
    if phone_number_id is None:
        raise RuntimeError("the connection's record names no number")
    access_token = connection.config_values["access_token"]
    with _refusing():
        await send_request(
            f"{settings.api_base_url}/{connection.details['waba_id']}/subscribed_apps",
            {
                "override_callback_uri": door_address("/inbound"),
                "verify_token": require_delivery_secret(settings.verify_token, "CHANNEL_WHATSAPP_VERIFY_TOKEN"),
            },
            asked="the webhook subscription",
            access_token=access_token,
        )
        await send_request(
            f"{settings.api_base_url}/{phone_number_id}/register",
            {"messaging_product": "whatsapp", "pin": connection.config_values["pin"].get_secret_value()},
            asked="the number's registration",
            access_token=access_token,
        )
        await provision_flow_encryption(phone_number_id, access_token)


async def revoke(connection: ConnectionRecord) -> Literal["skipped"]:  # noqa: ARG001 - the step's parameter; no connection's token is ended here
    """Answer ``skipped``: Meta documents no call that ends one number's subscription or its token."""
    return "skipped"


def check_connection_settings(own: WhatsAppConnectionOwn) -> None:
    """Refuse media caps and types that break a rule of the media settings beside the installation's."""
    media_ingest_own_checked(own.media)


CONNECTION_STEPS = ConnectionSteps(
    verify=verify,
    exchange=exchange,
    after_connect=after_connect,
    revoke=revoke,
    connection_settings=WhatsAppConnectionOwn,
    check_connection_settings=check_connection_settings,
)
