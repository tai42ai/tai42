"""The spec of a person's command sandbox: the profile's limits, whose reach each is read in, and the refusals."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.ownership import HeldNameGoneError, RecordDisabledError, RecordOutOfReachError
from tai42_contract.sandbox import SandboxRefusedError
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.command_server.session_identity import command_session_labels, command_workspace_key
from tai42_skeleton.connectors.command_server.session_spec import command_session_spec
from tai42_skeleton.operations.limits.store import PersonLimitsOverride

from ._servers import command_server
from .conftest import CommandSandbox, Deployment


def _tools_only(deployment: Deployment, person: str) -> None:
    deployment.limits.rows[person] = PersonLimitsOverride(network_reach="tools-only")


async def test_a_server_naming_no_profile_gets_the_default_s_limits(deployment: Deployment, command_image: str) -> None:
    spec = await command_session_spec("alice", command_server())
    assert spec.model_dump(exclude_defaults=True) == {
        "image": command_image,
        "home_path": "/home/sandbox",
        "workspace_key": command_workspace_key("alice", "default"),
        "durability": "persistent",
        "isolation": "container",
        "labels": command_session_labels("alice", "default"),
        "ttl_seconds": 1800,
    }
    assert spec.network == "egress"
    assert deployment.profile_reads == ["default"]


async def test_the_profile_is_read_in_the_server_s_owner_s_reach_and_its_values_are_the_spec_s(
    deployment: Deployment,
) -> None:
    spec = await command_session_spec("alice", command_server(profile="small"))
    limits = (spec.network, spec.cpu, spec.memory_mb, spec.disk_class, spec.ttl_seconds)
    assert limits == ("internal", 0.5, 256, "fast", 60)
    assert spec.workspace_key == command_workspace_key("alice", "small")
    with pytest.raises(RecordOutOfReachError, match=r"^sandbox profile small is not yours or does not exist$"):
        await command_session_spec("carol", command_server(profile="small", owner="alice"))


@pytest.mark.parametrize(
    ("profile", "refused", "text"),
    [
        ("off", RecordDisabledError, r"^sandbox profile off is disabled$"),
        ("old", HeldNameGoneError, r"^sandbox profile old does not exist \(deleted\)$"),
    ],
)
async def test_a_profile_disabled_or_gone_is_refused(
    deployment: Deployment, profile: str, refused: type[Exception], text: str
) -> None:
    with pytest.raises(refused, match=text):
        await command_session_spec("alice", command_server(profile=profile))


async def test_the_network_is_bounded_by_the_reach_of_the_session_s_person(deployment: Deployment) -> None:
    _tools_only(deployment, "carol")
    assert (await command_session_spec("alice", command_server(profile="small"))).network == "internal"
    _tools_only(deployment, "alice")
    with pytest.raises(SandboxRefusedError) as refused:
        await command_session_spec("alice", command_server(profile="small"))
    assert str(refused.value) == (
        "Alice's network reach is platform tools only; connector Acme asks for network internal"
    )
    assert (await command_session_spec("alice", command_server())).network == "none"


async def test_a_network_above_the_deployment_ceiling_is_refused_and_a_null_one_opens_on_it(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_MCP_SANDBOX_EGRESS", "none")
    with pytest.raises(SandboxRefusedError, match="network internal is above the deployment ceiling none"):
        await command_session_spec("alice", command_server(profile="small"))
    assert (await command_session_spec("alice", command_server())).network == "none"


@pytest.mark.parametrize(
    ("offered", "floor", "isolation"),
    [(("container",), "none", "container"), (("container", "vm"), "vm", "vm"), (("none",), "none", "none")],
)
async def test_the_isolation_is_a_container_s_or_the_vm_floor_and_none_where_the_sandbox_isolates_nobody(
    deployment: Deployment,
    provider: CommandSandbox,
    monkeypatch: pytest.MonkeyPatch,
    offered: Any,
    floor: str,
    isolation: str,
) -> None:
    provider.isolation = offered
    monkeypatch.setenv("TAI_MCP_SANDBOX_ISOLATION", floor)
    assert (await command_session_spec("alice", command_server())).isolation == isolation


async def test_with_no_command_image_a_sandbox_that_isolates_is_refused_and_one_on_the_host_is_not(
    deployment: Deployment, provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CONNECTORS_COMMAND_IMAGE")
    reset_all_settings()
    with pytest.raises(SandboxRefusedError, match="CONNECTORS_COMMAND_IMAGE is not set"):
        await command_session_spec("alice", command_server())
    provider.isolation = ("none",)
    assert (await command_session_spec("alice", command_server())).image == "CommandSandbox"
