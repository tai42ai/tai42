"""The wire models of the marketplace's vendor-app routes."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tai42_contract.connectors.models import (
    VendorAppDiscoveryView,
    VendorAppRequest,
    VendorAppView,
)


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


def test_the_vendor_app_discovery_names_the_client_a_sign_in_gets():
    view = VendorAppDiscoveryView(
        authorization_servers=["https://auth.example.invalid"],
        redirect_uris=["https://one.example.invalid/callback", "https://two.example.invalid/callback"],
        client_set=False,
        automatic_client="document",
    )
    assert VendorAppDiscoveryView.model_validate(view.model_dump(mode="json")) == view
    with pytest.raises(ValidationError, match="automatic_client"):
        VendorAppDiscoveryView.model_validate(view.model_dump() | {"automatic_client": True})
