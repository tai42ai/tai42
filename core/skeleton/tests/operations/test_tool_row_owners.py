"""The ``owner`` of a tool's row: the owner of the record behind the tool, null for a tool nobody owns."""

from __future__ import annotations

import pytest

from tai42_skeleton.app import instance
from tai42_skeleton.operations.tools import tool_tags
from tai42_skeleton.presets.store import PresetStoreView

from .._coroutine_running import run_within
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.mcp_surface import clean_server, presets_and_tools_removed_after
from .._fakes.mounted_deployment import MountedDeployment, deployment
from .._fakes.owned_tools import PRESET_WITH_BRANCH, RELAY_TOOLS, bind_preset, serve_relay
from .._fakes.ownership_check import every_role_reads_every_feature

__all__ = ["clean_server", "deployment", "presets_and_tools_removed_after"]

pytestmark = pytest.mark.usefixtures("process_app_bound", clean_server.__name__)


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch: pytest.MonkeyPatch) -> None:
    every_role_reads_every_feature(monkeypatch)


async def _owners_read(caller: str, *names: str) -> dict[str, str | None]:
    """The owner the row of each of ``names`` names to ``caller``; a tool with no row is left out."""
    with bound_caller_identity(caller):
        return {row["name"]: row["owner"] for row in await tool_tags() if row["name"] in names}


@pytest.mark.usefixtures("versioning_pg", presets_and_tools_removed_after.__name__)
@pytest.mark.parametrize("caller", ["alice", "bob"], ids=["owner", "sharee"])
def test_a_presets_row_and_its_branchs_name_its_owner(caller: str) -> None:
    async def body() -> None:
        await bind_preset(visibility="shared", shared_with=["bob"])
        assert await _owners_read(caller, "p", "p_exta", "vault") == {"p": "alice", "p_exta": "alice", "vault": None}

    run_within(instance.app.app_context(PRESET_WITH_BRANCH), body)


@pytest.mark.parametrize("caller", ["alice", "bob"], ids=["owner", "sharee"])
def test_a_custom_connectors_tools_row_and_its_branchs_name_its_owner(
    deployment: MountedDeployment, caller: str
) -> None:
    serve_relay(deployment, visibility="shared", shared_with=["bob"])

    async def body() -> None:
        assert await _owners_read(caller, *RELAY_TOOLS) == dict.fromkeys(RELAY_TOOLS, "alice")

    run_within(deployment.serving(), body)


def test_an_installed_connectors_tools_row_names_no_owner(deployment: MountedDeployment) -> None:
    async def body() -> None:
        assert await _owners_read("bob", "acme__send") == {"acme__send": None}

    run_within(deployment.serving(), body)


@pytest.mark.usefixtures("versioning_pg", presets_and_tools_removed_after.__name__)
def test_a_preset_whose_record_goes_under_the_read_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none_left(_view: PresetStoreView) -> list[object]:
        return []

    async def body() -> None:
        await bind_preset()
        monkeypatch.setattr(PresetStoreView, "list_preset_ownership", none_left)
        assert await _owners_read("alice", "p", "p_exta", "vault") == {"vault": None}

    run_within(instance.app.app_context(PRESET_WITH_BRANCH), body)
