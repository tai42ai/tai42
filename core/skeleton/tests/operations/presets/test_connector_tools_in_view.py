"""A mounted server's tool is in reach where whoever it is asked of may use its connector, at both doors alike.

The connector ``acme`` is private to the principals ``acme_users`` holds, its tools served under ``notes``; the
connector ``open`` is everyone's.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace

import mcp.types
import pytest
from tai42_contract.presets import PRESET_KIND

from tai42_skeleton.app import instance
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.connectors.managed_listing import mounted_server
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.providers.registry import ConnectorEntry, get_connector, register_connector
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.operations.presets.create import create_preset
from tai42_skeleton.operations.presets.ownership import share_preset
from tai42_skeleton.tools.binding.errors import UnreachedToolError
from tai42_skeleton.tools.dispatch_gate import enforce_dispatch_gate, own_view, refuse_unreached, tools_in_reach
from tai42_skeleton.tools.stage_frames import record_frame

from ..._coroutine_running import run_within
from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.live_principals import every_owner_live
from ..._fakes.ownership_check import every_role_reads_every_feature
from ...connectors.conftest import form_descriptor, installed
from .conftest import _manifest, _preset

SEARCH, BRANCH, OPEN = "notes__search", "notes__search_exta", "open__search"
MOUNTED = [SEARCH, BRANCH, OPEN]


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch: pytest.MonkeyPatch, _presets_owned_by_the_deployment: None) -> None:
    every_role_reads_every_feature(monkeypatch)
    every_owner_live(monkeypatch)


@pytest.fixture
def asked() -> list[str | None]:
    """Each principal the registry was asked the usable connectors of, in order."""
    return []


@pytest.fixture(autouse=True)
def acme_users(monkeypatch: pytest.MonkeyPatch, asked: list[str | None]) -> Iterator[set[str]]:
    """The principals who may use ``acme``, ``alice`` alone at first."""
    users = {"alice"}

    def everyones() -> dict[str, ConnectorEntry]:
        return {each.descriptor.id: each for each in registry.list_connectors() if each.descriptor.id != "acme"}

    async def usable(principal: str | None) -> dict[str, ConnectorEntry]:
        asked.append(principal)
        return everyones() | ({"acme": get_connector("acme")} if principal in users else {})

    monkeypatch.setattr(registry, "everyones_connectors", everyones)
    monkeypatch.setattr(registry, "connectors_usable", usable)
    with registry.registrations_fresh():
        yield users


pytestmark = pytest.mark.usefixtures("versioning_pg", "door_context")


def _mount(connector_id: str, *, name: str) -> None:
    """Mount ``connector_id``'s one server, its tool ``search`` and a branch of it served under ``name``."""
    register_connector(installed(form_descriptor(connector_id, "mail")))
    settings = MountedServerSettings(connector_id=connector_id, sub_service="mail", extensions={"search": [["exta"]]})
    server = mounted_server(replace(get_connector(connector_id), name=name), "mail", settings, None)
    instance.app._mounted_servers[server.title] = server
    listed = mcp.types.Tool(name="search", inputSchema={"type": "object", "properties": {}})
    instance.app._tool_binding.mcp_tools(server.config, [listed])


def _in_app(body: Callable[[], Awaitable[None]]) -> None:
    async def mounted() -> None:
        _mount("acme", name="notes")
        _mount("open", name="open")
        await body()

    run_within(instance.app.app_context(_manifest()), mounted)


async def _named_for_later(app: TaiMCP, name: str) -> None:
    await refuse_unreached(app, [name])


async def _refused(name: str) -> str:
    """The one refusal of ``name`` by the dispatch gate and by a run that names it for later."""
    words = set()
    for refusing in (enforce_dispatch_gate, _named_for_later):
        with pytest.raises(UnreachedToolError) as caught:
            await refusing(instance.app, name)
        assert (caught.value.status, caught.value.tool_name) == (404, name)
        words.add(str(caught.value))
    (one,) = words
    return one


async def _reached(*names: str) -> set[str]:
    """The names among ``names`` in reach, the listing and the dispatch gate answering alike."""
    reached = await tools_in_reach(instance.app, names)
    for name in names:
        if name in reached:
            await enforce_dispatch_gate(instance.app, name)
        else:
            assert await _refused(name) == f"unknown tool: {name}"
    return reached


def test_a_private_connectors_tools_are_in_the_view_of_whoever_may_use_it_alone() -> None:
    async def body() -> None:
        with bound_caller_identity("alice"):
            assert await _reached(*MOUNTED, "echo") == {*MOUNTED, "echo"}
        with bound_caller_identity("bob"):
            assert await _reached(*MOUNTED, "echo") == {OPEN, "echo"}
            with pytest.raises(UnreachedToolError, match="unknown tool: notes__search"):
                await instance.app.tools.run_tool(SEARCH, {})

    _in_app(body)


def test_a_tool_a_shared_preset_holds_is_used_with_its_owners_right_to_the_connector(acme_users: set[str]) -> None:
    async def body() -> None:
        await _preset("alice", "outer", SEARCH, share_with=["bob"])
        await _preset("alice", "other", "echo", share_with=["bob"])
        with bound_caller_identity("bob"):
            with record_frame(PRESET_KIND, "outer"):
                assert await _reached(*MOUNTED) == {SEARCH, OPEN}
                assert await own_view(instance.app, MOUNTED) == {OPEN}
            with record_frame(PRESET_KIND, "other"):
                assert await _reached(*MOUNTED) == {OPEN}
        # The holder's owner decides, not the caller.
        acme_users.clear()
        acme_users.add("bob")
        with bound_caller_identity("bob"):
            assert await _reached(SEARCH) == {SEARCH}
            with record_frame(PRESET_KIND, "outer"):
                assert await _reached(SEARCH) == set()

    _in_app(body)


def test_a_preset_over_a_private_connectors_tool_is_asked_as_the_preset() -> None:
    async def body() -> None:
        with bound_caller_identity("alice"):
            await create_preset(
                name="over", base_tool=SEARCH, description="d", fixed_kwargs={}, extensions=[], output_schema=None
            )
            await share_preset("over", ["bob"])
        with bound_caller_identity("bob"):
            assert await _reached("over", SEARCH) == {"over"}

    _in_app(body)


@pytest.mark.usefixtures("as_the_platform")
def test_where_no_principal_acts_the_whole_list_is_in_view(asked: list[str | None]) -> None:
    async def body() -> None:
        assert await _reached(*MOUNTED) == set(MOUNTED)
        assert asked == []

    _in_app(body)


def test_a_listing_asks_the_registry_once_of_each_principal(asked: list[str | None]) -> None:
    async def body() -> None:
        await _preset("alice", "outer", SEARCH, share_with=["bob"])
        asked.clear()
        with bound_caller_identity("bob"), record_frame(PRESET_KIND, "outer"):
            await tools_in_reach(instance.app, MOUNTED)
        assert sorted(map(str, asked)) == ["alice", "bob"]

    _in_app(body)


def test_nothing_is_read_for_a_tool_of_a_connector_that_is_everyones(asked: list[str | None]) -> None:
    async def body() -> None:
        # Reading the record in flight would refuse the name: the record is gone.
        with bound_caller_identity("bob"), record_frame(PRESET_KIND, "gone"):
            assert await _reached(OPEN) == {OPEN}
            assert asked == []
            assert await _refused(SEARCH) == "preset gone does not exist (deleted)"

    _in_app(body)
