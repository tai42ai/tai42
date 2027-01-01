"""Every GitHub tool declares its native ``github``/``provisioning`` tags at registration."""

from __future__ import annotations

import importlib

import pytest

_GITHUB_TOOLS = [
    "create_github_webhook",
    "delete_github_webhook",
    "list_github_webhooks",
]

# Importing the tool modules runs their registration through the null app bound in conftest, which
# records the declared tags.
for _name in _GITHUB_TOOLS:
    importlib.import_module(f"tai42_tools_github.tools.{_name}")


@pytest.mark.parametrize("name", _GITHUB_TOOLS)
def test_github_tool_tagged(name: str, null_app) -> None:
    assert null_app.tools.tags[name] == {"github", "provisioning"}
