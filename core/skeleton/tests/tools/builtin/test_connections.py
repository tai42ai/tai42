"""Builtin ``connection_request``: a session's ``external`` ask whose link opens the connector's connect dialog."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.interactions import AskAnswer
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.providers import connectable, registry
from tai42_skeleton.interactions.ask.prepared import AskShape
from tai42_skeleton.interactions.session_ask import session_asker
from tai42_skeleton.tools.builtin.connections import NO_SESSION_REFUSAL, connection_request

from ..._deployment_settings import set_public_base_url
from ...connectors.conftest import install, make_form_stdio_descriptor


@pytest.fixture
def widgets_installed() -> Iterator[None]:
    """The installed connector ``widgets``, its display name ``Widgets``."""
    install(make_form_stdio_descriptor(connector_id="widgets"))
    yield
    registry.reset_registry()


class _Asker:
    """A session's asker that resolves the ask's link as the machinery does and answers as the flow's last step does."""

    session_id = "session-1"
    owner = "alice"

    def __init__(self) -> None:
        self.asked: list[dict[str, Any]] = []

    async def answered_conversation(self) -> None:
        return None

    async def ask(
        self, shape: AskShape, *, answer_format: str, schema: Any, verifier: Any, expiry_at: datetime | None
    ) -> AskAnswer:
        assert callable(shape.link)
        link = await shape.link("https://deploy.example/api/interactions/callback/TKT")
        self.asked.append({"shape": shape, "link": link, "answer_format": answer_format, "schema": schema})
        return AskAnswer(answer={"connection_id": "conn-1"}, reply_to=None, params=None)


async def test_outside_a_session_there_is_no_owner_to_ask() -> None:
    with pytest.raises(ToolError) as refused:
        await connection_request("acme")
    assert str(refused.value) == NO_SESSION_REFUSAL


@pytest.mark.usefixtures("widgets_installed")
async def test_the_ask_is_external_its_link_the_connect_dialog_carrying_its_id(monkeypatch: pytest.MonkeyPatch) -> None:
    set_public_base_url(monkeypatch, "https://deploy.example")
    asker = _Asker()
    with session_asker(asker):
        answered = await connection_request("widgets")
    assert answered == {"connection_id": "conn-1"}
    (asked,) = asker.asked
    ask_id = asked["shape"].interaction_id
    assert ask_id
    assert asked["link"] == f"https://deploy.example/connectors/widgets?connect=1&ask={ask_id}"
    assert asked["answer_format"] == "external"
    assert asked["schema"]["required"] == ["connection_id"]


@pytest.mark.usefixtures("widgets_installed")
async def test_the_ask_names_the_service_by_its_installed_display_name(monkeypatch: pytest.MonkeyPatch) -> None:
    set_public_base_url(monkeypatch, "https://deploy.example")
    asker = _Asker()
    with session_asker(asker):
        await connection_request("widgets")
    (asked,) = asker.asked
    assert asked["shape"].question == "Connect Widgets"


@pytest.mark.usefixtures("widgets_installed")
@pytest.mark.parametrize("declared", ["/ui/services", "/ui/services/"])
async def test_the_link_stands_under_the_declared_connectors_page(
    monkeypatch: pytest.MonkeyPatch, declared: str
) -> None:
    set_public_base_url(monkeypatch, "https://deploy.example")
    monkeypatch.setenv("HOSTED_UI_CONNECTORS_PATH", declared)
    reset_all_settings()
    asker = _Asker()
    with session_asker(asker):
        await connection_request("widgets")
    (asked,) = asker.asked
    ask_id = asked["shape"].interaction_id
    assert asked["link"] == f"https://deploy.example/ui/services/widgets?connect=1&ask={ask_id}"


@pytest.mark.usefixtures("widgets_installed")
async def test_the_connector_is_read_in_the_session_owner_s_reach(monkeypatch: pytest.MonkeyPatch) -> None:
    set_public_base_url(monkeypatch, "https://deploy.example")
    read: list[str | None] = []

    async def usable(principal: str | None) -> dict[str, registry.ConnectorEntry]:
        read.append(principal)
        return {}

    async def through_nothing(*_args: Any) -> set[str]:
        return set()

    monkeypatch.setattr(registry, "everyones_connectors", dict)
    monkeypatch.setattr(registry, "connectors_usable", usable)
    monkeypatch.setattr(connectable, "connectors_through_things", through_nothing)
    asker = _Asker()
    with session_asker(asker), pytest.raises(ToolError) as refused:
        await connection_request("widgets")
    assert str(refused.value) == "connector widgets is not yours or does not exist"
    assert read == ["alice"]
    assert asker.asked == []


@pytest.mark.usefixtures("widgets_installed")
async def test_a_connector_the_registry_does_not_hold_is_refused_and_nothing_is_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_public_base_url(monkeypatch, "https://deploy.example")
    asker = _Asker()
    with session_asker(asker), pytest.raises(ToolError) as refused:
        await connection_request("gadgets")
    assert str(refused.value) == "connector gadgets is not yours or does not exist"
    assert asker.asked == []
