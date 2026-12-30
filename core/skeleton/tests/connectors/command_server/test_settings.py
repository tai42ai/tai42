"""The command image's setting: named by digest or unset."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tai42_skeleton.connectors.command_server.settings import CommandServerSettings, command_server_settings


def test_an_image_named_by_digest_is_read(command_image: str) -> None:
    assert command_server_settings().command_image == command_image


@pytest.mark.parametrize("value", [None, ""])
def test_an_absent_or_empty_value_is_unset(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    monkeypatch.delenv("CONNECTORS_COMMAND_IMAGE", raising=False)
    if value is not None:
        monkeypatch.setenv("CONNECTORS_COMMAND_IMAGE", value)
    assert CommandServerSettings().command_image is None


@pytest.mark.parametrize(
    "value",
    ["registry.test/mcp", "registry.test/mcp:1.0", "@sha256:" + "a" * 64, "mcp@sha256:" + "a" * 63, "mcp@sha256:abc"],
)
def test_an_image_not_named_by_digest_is_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("CONNECTORS_COMMAND_IMAGE", value)
    with pytest.raises(ValidationError, match="command_image"):
        CommandServerSettings()
