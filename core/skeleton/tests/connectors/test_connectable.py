"""The connectable: a connector out of a principal's reach, a tool of it held by a shared thing they may use."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from tai42_contract.connectors import ConnectorOutOfReachError
from tai42_contract.presets import PresetBody
from tai42_contract.sessions import AgentTemplateBody, AgentTemplateOwnership
from tai42_contract.versioning.models import DocumentRecord

from tai42_skeleton.app import instance
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.providers.registry import (
    ConnectorEntry,
    connectors_shown,
    get_connector,
    register_connector,
    unusable_connectors,
    usable_connector,
)
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.presets.create import create_preset
from tai42_skeleton.operations.presets.ownership import share_preset, unshare_preset
from tai42_skeleton.presets.store import PresetStoreView
from tai42_skeleton.sessions.template_store import AgentTemplateStore, agent_template_store
from tai42_skeleton.tools.naming import normalized_name

from .._coroutine_running import run_within
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.mcp_surface import presets_and_tools_removed_after
from .._fakes.ownership_check import every_role_reads_every_feature
from .conftest import installed, make_oauth_descriptor

_MANIFEST = Manifest.model_validate(
    {
        "extensions_modules": ["tests.presets._ext_fixtures"],
        "tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["echo", "plan_tool"]}],
    }
)

SEARCH = normalized_name("acme", "search")


@pytest.fixture(autouse=True)
def _presets_and_tools_removed(request: pytest.FixtureRequest) -> None:
    request.getfixturevalue(presets_and_tools_removed_after.__name__)


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch: pytest.MonkeyPatch) -> None:
    every_role_reads_every_feature(monkeypatch)
    every_owner_live(monkeypatch)


@pytest.fixture(autouse=True)
def acme_users(monkeypatch: pytest.MonkeyPatch) -> Iterator[set[str]]:
    """The principals ``acme`` is within reach of, ``alice`` alone at first; every other connector is everyone's."""
    users = {"alice"}

    async def reached(principal: str | None) -> dict[str, ConnectorEntry]:
        return {each.descriptor.id: each for each in registry.list_connectors() if _is_of(each, principal)}

    def _is_of(entry: ConnectorEntry, principal: str | None) -> bool:
        return entry.descriptor.id != "acme" or principal in users

    def everyones() -> dict[str, ConnectorEntry]:
        return {each.descriptor.id: each for each in registry.list_connectors() if each.descriptor.id != "acme"}

    monkeypatch.setattr(registry, "everyones_connectors", everyones)
    monkeypatch.setattr(registry, "connectors_in_reach", reached)
    monkeypatch.setattr(registry, "connectors_usable", reached)
    with registry.registrations_fresh():
        yield users


pytestmark = pytest.mark.usefixtures("versioning_pg", "door_context")


def _in_app(body: Callable[[], Awaitable[None]]) -> None:
    async def with_connectors() -> None:
        register_connector(installed(make_oauth_descriptor()))
        register_connector(installed(make_oauth_descriptor(connector_id="open")))
        await body()

    run_within(instance.app.app_context(_MANIFEST), with_connectors)


async def _preset(owner: str, name: str, *holds: str, share_with: list[str] | None = None) -> None:
    """``owner``'s preset ``name``, its active version composing each of ``holds``, shared with ``share_with``."""
    with bound_caller_identity(owner):
        await create_preset(
            name=name, base_tool="echo", description="d", fixed_kwargs={"text": name}, extensions=[], output_schema=None
        )
        if share_with is not None:
            await share_preset(name, share_with)
    await _composing(name, {"refs": list(holds)})


async def _composing(name: str, plan: dict[str, Any]) -> None:
    body = PresetBody(base_tool="plan_tool", description="d", fixed_kwargs={"plan": plan})
    await instance.app.versioning.store.save_version("preset", name, body.model_dump())


async def _agent(owner: str, name: str, tools: list[str] | None) -> None:
    fields = AgentTemplateBody(kind="neutral", instructions="Answer.", tools=tools)
    await agent_template_store().create(
        name, fields, AgentTemplateOwnership(owner=owner, visibility="shared", shared_with="*")
    )


async def _connectable(principal: str) -> bool:
    """Whether ``acme`` is ``principal``'s to connect to, asked of every read that says so."""
    shown = "acme" in await connectors_shown(principal)
    refused = await unusable_connectors(["acme", "open"], principal)
    if shown:
        assert await usable_connector("acme", principal) is get_connector("acme")
        assert refused == {}
    else:
        with pytest.raises(ConnectorOutOfReachError):
            await usable_connector("acme", principal)
        assert refused == {"acme": "connector acme is not yours or does not exist"}
    return shown


def test_a_connector_a_shared_preset_uses_is_connectable_for_its_sharee_alone() -> None:
    async def body() -> None:
        await _preset("alice", "outer", SEARCH, share_with=["bob"])
        assert await _connectable("bob")
        assert not await _connectable("carol")
        assert "acme" not in await registry.connectors_usable("bob")

    _in_app(body)


def test_a_connector_is_connectable_while_the_thing_is_shared() -> None:
    async def body() -> None:
        await _preset("alice", "outer", SEARCH, share_with=["bob"])
        assert await _connectable("bob")
        with bound_caller_identity("alice"):
            await unshare_preset("outer")
        assert not await _connectable("bob")

    _in_app(body)


def test_a_connector_a_shared_agent_names_is_connectable_and_one_its_pattern_picks_is_not() -> None:
    async def body() -> None:
        await _agent("alice", "picks", ["acme__*"])
        await _agent("alice", "default", None)
        assert not await _connectable("bob")
        await _agent("alice", "names", [SEARCH])
        assert await _connectable("bob")

    _in_app(body)


def test_a_connector_is_reached_through_a_private_preset_a_shared_thing_holds() -> None:
    async def body() -> None:
        await _preset("alice", "inner", SEARCH)
        await _preset("alice", "middle", "inner")
        assert not await _connectable("bob")
        await _agent("alice", "helper", ["middle"])
        assert await _connectable("bob")

    _in_app(body)


def test_a_link_its_holder_s_owner_may_not_use_leads_nowhere() -> None:
    async def body() -> None:
        await _preset("alice", "inner", SEARCH)
        await _preset("carol", "outer", "inner", share_with=["bob"])
        assert not await _connectable("bob")
        with bound_caller_identity("alice"):
            await share_preset("inner", ["carol"])
        assert await _connectable("bob")

    _in_app(body)


def test_presets_that_hold_each_other_are_read_once() -> None:
    async def body() -> None:
        await _preset("alice", "one", "two", share_with=["bob"])
        await _preset("alice", "two", "one")
        assert not await _connectable("bob")

    _in_app(body)


def test_a_thing_whose_owner_lost_the_connector_makes_it_connectable_for_nobody(acme_users: set[str]) -> None:
    async def body() -> None:
        await _preset("alice", "outer", SEARCH, share_with=["bob"])
        acme_users.clear()
        assert not await _connectable("bob")
        assert not await _connectable("alice")

    _in_app(body)


def test_a_tool_of_another_connector_makes_none_connectable() -> None:
    async def body() -> None:
        await _preset("alice", "outer", normalized_name("open", "search"), "acme_search", share_with=["bob"])
        assert not await _connectable("bob")

    _in_app(body)


def test_a_tool_of_one_of_several_sub_services_makes_its_connector_connectable() -> None:
    async def body() -> None:
        await _preset("alice", "outer", normalized_name("acme_mail", "search"), share_with=["bob"])
        assert await _connectable("bob")

    _in_app(body)


def test_a_preset_whose_body_cannot_be_read_holds_nothing_and_stops_no_read() -> None:
    async def body() -> None:
        await _preset("alice", "outer", SEARCH, share_with=["bob"])
        await _preset("alice", "broken", share_with=["bob", "carol"])
        await _composing("broken", {"refs": [SEARCH], "steps": "none"})
        assert await _connectable("bob")
        assert not await _connectable("carol")

    _in_app(body)


def test_the_things_are_read_once_and_only_for_a_connector_out_of_reach(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[str] = []
    presets, agents = PresetStoreView.list_presets, AgentTemplateStore.list_ownership

    async def presets_counted(self: PresetStoreView) -> list[DocumentRecord]:
        reads.append("presets")
        return await presets(self)

    async def agents_counted(self: AgentTemplateStore) -> list[tuple[str, AgentTemplateOwnership]]:
        reads.append("agents")
        return await agents(self)

    async def body() -> None:
        await _preset("alice", "inner", SEARCH)
        await _preset("alice", "outer", "inner", share_with=["bob"])
        monkeypatch.setattr(PresetStoreView, "list_presets", presets_counted)
        monkeypatch.setattr(AgentTemplateStore, "list_ownership", agents_counted)
        await usable_connector("open", "bob")
        assert await unusable_connectors(["open", "gone"], "bob") == {
            "gone": "connector gone is not yours or does not exist"
        }
        await connectors_shown("alice")
        assert await connectors_shown(None) == {"open": get_connector("open")}
        assert reads == []
        await usable_connector("acme", "bob")
        assert reads == ["presets", "agents"]

    _in_app(body)
