"""The public addresses of the channel's own doors, as they are named to Meta."""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai42_channel_whatsapp.settings import require_delivery_setting

_mount_base: str | None = None


def keep_mount_base(mount_base: str) -> None:
    """Keep the base the channel's routes are mounted at, which the app tells only while they register."""
    global _mount_base
    _mount_base = mount_base


def door_address(path: str) -> str:
    """The public address of the channel's route ``path``.

    Raises ``ChannelDeliveryError`` where the deployment declares no public address.
    """
    base = require_delivery_setting(tai42_app.http.public_base_url(), "TAI_PUBLIC_BASE_URL")
    if _mount_base is None:
        raise RuntimeError("the WhatsApp channel's routes are not registered, so its doors have no address")
    return f"{base}{_mount_base}{path}"
