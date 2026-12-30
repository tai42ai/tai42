"""The public addresses of the channel's own doors."""

from __future__ import annotations

import pytest
from tai42_contract.channels import ChannelDeliveryError

from tai42_channel_whatsapp import deployment

from .conftest import MOUNT_BASE, _StubApp


def test_a_door_is_the_public_address_then_the_mount_then_the_path(stub_app: _StubApp):
    assert deployment.door_address("/flow-data") == "https://app.example/api/channels/whatsapp/flow-data"


def test_a_door_follows_the_mount_the_channel_was_given(stub_app: _StubApp):
    deployment.keep_mount_base("/api/lines/chat")
    try:
        assert deployment.door_address("/inbound") == "https://app.example/api/lines/chat/inbound"
    finally:
        deployment.keep_mount_base(MOUNT_BASE)


def test_a_door_of_a_deployment_with_no_public_address_is_refused(stub_app: _StubApp):
    stub_app.http.public_url = None

    with pytest.raises(ChannelDeliveryError, match="set TAI_PUBLIC_BASE_URL"):
        deployment.door_address("/flow-data")
