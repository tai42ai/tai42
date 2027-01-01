"""Every Twilio tool declares its native ``twilio``/``provisioning`` tags at registration."""

from __future__ import annotations

import importlib

import pytest

_TWILIO_TOOLS = [
    "get_twilio_number_webhook",
    "list_twilio_numbers",
    "set_twilio_number_webhook",
]

# Importing the tool modules runs their registration through the null app bound in conftest, which
# records the declared tags.
for _name in _TWILIO_TOOLS:
    importlib.import_module(f"tai42_tools_twilio.tools.{_name}")


@pytest.mark.parametrize("name", _TWILIO_TOOLS)
def test_twilio_tool_tagged(name: str, null_app) -> None:
    assert null_app.tools.tags[name] == {"twilio", "provisioning"}
