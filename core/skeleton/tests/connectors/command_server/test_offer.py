"""Where a command server is offered, and the line that says why it is not."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_skeleton.connectors.command_server import offer
from tai42_skeleton.connectors.command_server.offer import command_server_refusal

from ..._fakes.access_control_gate import set_access_control
from .conftest import CommandSandbox

_NOT_ISOLATED = (
    "The deployment's sandbox does not keep one person's MCP server from another's files; "
    "a command server is offered only while the deployment has one member."
)


def _principals(monkeypatch: pytest.MonkeyPatch, *rows: tuple[str, bool]) -> None:
    """Access control on over principals of each ``(kind, disabled)``."""
    set_access_control(monkeypatch, enable=True)

    async def listed() -> list[dict[str, Any]]:
        return [{"user_id": f"p{n}", "kind": kind, "disabled": disabled} for n, (kind, disabled) in enumerate(rows)]

    monkeypatch.setattr(offer, "list_principals", listed)


@pytest.mark.usefixtures("no_provider", "command_image")
async def test_no_provider_offers_none() -> None:
    assert await command_server_refusal() == "The deployment runs no sandbox."


@pytest.mark.usefixtures("command_image")
@pytest.mark.parametrize("isolation", [("container",), ("vm",), ("none", "container")])
async def test_an_isolating_provider_with_an_image_offers_it_to_any_number_of_members(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch, isolation: tuple[str, ...]
) -> None:
    provider.isolation = isolation
    _principals(monkeypatch, ("human", False), ("human", False))
    assert await command_server_refusal() is None


async def test_an_isolating_provider_with_no_image_offers_none(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CONNECTORS_COMMAND_IMAGE", raising=False)
    assert await command_server_refusal() == (
        "The deployment runs no command servers: CONNECTORS_COMMAND_IMAGE is not set."
    )


@pytest.mark.usefixtures("access_control_off")
async def test_a_provider_that_does_not_isolate_offers_it_to_the_one_principal_with_no_image(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CONNECTORS_COMMAND_IMAGE", raising=False)
    provider.isolation = ("none",)
    assert await command_server_refusal() is None


@pytest.mark.parametrize(
    ("rows", "refusal"),
    [
        ([("human", False)], None),
        ([("human", False), ("human", True), ("service", False), ("deployment", False)], None),
        ([("human", False), ("human", False)], _NOT_ISOLATED),
        ([("deployment", False), ("human", True)], _NOT_ISOLATED),
    ],
)
async def test_a_provider_that_does_not_isolate_offers_it_while_one_enabled_person_stands(
    provider: CommandSandbox,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[tuple[str, bool]],
    refusal: str | None,
) -> None:
    provider.isolation = ("none",)
    _principals(monkeypatch, *rows)
    assert await command_server_refusal() == refusal
