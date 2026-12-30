"""The deployment's forms key, registered on a number as it is connected.

Meta encrypts what a form sends to the data endpoint to the business PUBLIC key registered on the
SENDING number; the endpoint decrypts it with ``CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY``. The public key is
derived from that private key, so nobody copies key material by hand.
"""

from __future__ import annotations

from pydantic import SecretStr

from tai42_channel_whatsapp.flow_assets import set_business_public_key
from tai42_channel_whatsapp.flow_crypto import load_private_key, public_key_pem
from tai42_channel_whatsapp.settings import whatsapp_settings


async def provision_flow_encryption(phone_number_id: str, access_token: SecretStr) -> None:
    """Register the public key of the deployment's forms key on ``phone_number_id``; with no key set, do nothing.

    Raises ``ValueError`` where the private key is not a readable RSA key, and ``ChannelDeliveryError``
    where the registration fails.
    """
    settings = whatsapp_settings()
    private_pem = settings.flow_private_key.get_secret_value() if settings.flow_private_key is not None else ""
    if not private_pem:
        return
    passphrase = settings.flow_private_key_passphrase
    private_key = load_private_key(private_pem, passphrase.get_secret_value() if passphrase is not None else None)
    await set_business_public_key(phone_number_id, public_key_pem(private_key), access_token=access_token)
