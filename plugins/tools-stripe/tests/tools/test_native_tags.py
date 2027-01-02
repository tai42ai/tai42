"""Every Stripe tool declares its native ``stripe``/``payments`` tags at registration."""

from __future__ import annotations

import importlib

import pytest

_STRIPE_TOOLS = [
    "confirm_stripe_payment",
    "create_stripe_checkout",
    "create_stripe_payment_link",
    "create_stripe_webhook_endpoint",
    "delete_stripe_webhook_endpoint",
    "expire_stripe_checkout",
    "list_stripe_webhook_endpoints",
    "reconcile_stripe_payments",
]

# Importing the tool modules runs their registration through the null app bound in conftest, which
# records the declared tags.
for _name in _STRIPE_TOOLS:
    importlib.import_module(f"tai42_tools_stripe.tools.{_name}")


@pytest.mark.parametrize("name", _STRIPE_TOOLS)
def test_stripe_tool_tagged(name: str, null_app) -> None:
    assert null_app.tools.tags[name] == {"stripe", "payments"}
