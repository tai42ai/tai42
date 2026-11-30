"""The wire models of the marketplace's vendor-app routes and the look-up of an address."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tai42_contract.connectors.models import (
    DiscoverAddressRequest,
    DiscoveredServerView,
    VendorAppDiscoveryView,
    VendorAppRequest,
    VendorAppView,
)


def test_the_look_up_names_an_address():
    assert DiscoverAddressRequest(address="https://mcp.example.invalid").address == "https://mcp.example.invalid"
    with pytest.raises(ValidationError, match="extra"):
        DiscoverAddressRequest.model_validate({"address": "https://a", "provider_id": "x"})


def test_the_discovered_view_round_trips():
    view = DiscoveredServerView(
        url="https://mcp.example.invalid",
        resource="https://mcp.example.invalid",
        issuer="https://auth.example.invalid",
        authorization_servers=["https://auth.example.invalid"],
        registration_supported=True,
        automatic_client=True,
        scopes_supported=["read"],
        suggested_id="mcp",
        suggested_display_name="Mcp",
    )
    assert DiscoveredServerView.model_validate(view.model_dump(mode="json")) == view


def test_the_vendor_app_secret_is_never_shown():
    body = VendorAppRequest(client_id="c", client_secret="s")  # type: ignore[arg-type]
    assert "s" not in repr(body.client_secret)
    assert "secret_set" in VendorAppView.model_fields
    assert "client_secret" not in VendorAppView.model_fields


def test_the_vendor_app_needs_a_client_id_and_a_known_method():
    with pytest.raises(ValidationError):
        VendorAppRequest(client_id="")
    with pytest.raises(ValidationError):
        VendorAppRequest.model_validate({"client_id": "c", "token_endpoint_auth_method": "private_key_jwt"})


def test_the_vendor_app_discovery_says_whether_a_client_is_set():
    view = VendorAppDiscoveryView(authorization_servers=["https://auth.example.invalid"], client_set=False)
    assert view.redirect_uri is None
