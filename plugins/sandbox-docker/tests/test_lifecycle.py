"""Session lifecycle against the in-memory engine fake: create, image and
network provisioning, teardown/reap volume behaviour, and orphan recovery."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import timedelta
from typing import Any
from unittest.mock import ANY

import aiohttp
import pytest
from aiodocker.exceptions import DockerError  # pyright: ignore[reportMissingImports]
from pydantic import SecretStr
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    ProviderCapabilities,
    SandboxEnvironmentCapability,
    SandboxError,
    SandboxNetwork,
    SandboxResourceReading,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)
from tai42_kit.sandbox import (
    MARKER_DURABILITY,
    MARKER_NETWORK,
    MARKER_ROW,
    MARKER_SANDBOX,
    MARKER_WAY_HOSTS,
    MARKER_WORKSPACE,
    ClaimLostError,
    SandboxDiskGoneError,
)
from tai42_kit.sandbox.conformance_harness import moved_clock, no_claim_to_lose, runtime_of
from tai42_kit.sandbox.exec_channels import base_env_write_command, block_stdin, env_block
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.settings import SandboxSettings

from tai42_sandbox_docker.container_config import MARKER_MAC, MARKER_MAKE, home_volume_name, workspace_volume_name
from tai42_sandbox_docker.netfilter import own_accepts_removal_script
from tai42_sandbox_docker.provider import DockerSandbox
from tai42_sandbox_docker.tier_networks import TIER_NETWORKS, build_network_config

from .conftest import (
    CAPLESS_ENGINE_INFO,
    HOLDING_ENGINE_INFO,
    FakeContainer,
    FakeDocker,
    FakeVolume,
    docker_sandbox,
    session_spec,
)


async def _container_of(fake_docker: FakeDocker, session: Any) -> FakeContainer:
    runtime_id = (await runtime_of(session)).id
    [container] = [c for c in fake_docker.store_containers if c.id == runtime_id]
    return container


async def test_create_ephemeral_session(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsE"))

    assert session.workspace_path == "/workspace"
    assert len(fake_docker.store_containers) == 1
    container = fake_docker.store_containers[0]
    assert container.running


async def test_the_session_s_env_is_written_over_stdin_into_the_private_directory_and_is_in_no_engine_payload(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_docker.seed_image("img:1")
    payloads: list[dict[str, Any]] = []
    created = FakeContainer.exec

    async def recorded(container: FakeContainer, **kwargs: Any) -> Any:
        payloads.append(kwargs)
        return await created(container, **kwargs)

    monkeypatch.setattr(FakeContainer, "exec", recorded)
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsV", env={"TOKEN": SecretStr("s3cr3t")}))
    container = await _container_of(fake_docker, session)
    [write] = container.execs
    assert write.cmd[4:] == base_env_write_command("/run/tai42/tai-env")
    assert write.attachment is not None
    assert b"".join(write.attachment.written) == b"export HOME='/home/user'\nexport TOKEN='s3cr3t'\n"
    assert write.attachment.input_ended

    await session.exec(["true"], env={"OVERLAY": SecretStr("an0ther")}, timeout_seconds=5)
    [_, ran] = container.execs
    assert ran.attachment is not None
    assert b"".join(ran.attachment.written) == block_stdin(env_block({"OVERLAY": SecretStr("an0ther")}))
    described = repr((container.config, payloads))
    assert "s3cr3t" not in described
    assert "an0ther" not in described
    assert all("environment" not in payload for payload in payloads)


async def test_missing_image_is_pulled_under_missing_policy(fake_docker: FakeDocker) -> None:
    sandbox = docker_sandbox(fake_docker, pull_policy="missing")
    await sandbox.create_session(session_spec(workspace_key="wsP"))
    assert fake_docker.pulled == ["img:1"]


async def test_missing_image_under_never_policy_raises(fake_docker: FakeDocker) -> None:
    sandbox = docker_sandbox(fake_docker, pull_policy="never")
    with pytest.raises(SandboxError, match="airgapped"):
        await sandbox.create_session(session_spec(workspace_key="wsN"))
    assert fake_docker.pulled == []


@pytest.mark.parametrize("tier", ["none", "internal", "egress"])
async def test_a_container_joins_its_tier_s_network_made_where_none_stands(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, tier: SandboxNetwork
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    monkeypatch.setattr(sandbox, "sandbox_settings", lambda: SandboxSettings(internal_cidrs=["10.10.0.0/16"]))
    session = await sandbox.create_session(session_spec(network=tier))

    network = TIER_NETWORKS[tier].name
    assert fake_docker.network_configs == [build_network_config(tier)]
    container = await _container_of(fake_docker, session)
    assert container.config["HostConfig"]["NetworkMode"] == network
    mac_address = container.config["Labels"][MARKER_MAC]
    assert container.config["NetworkingConfig"] == {"EndpointsConfig": {network: {"MacAddress": mac_address}}}


async def test_a_persistent_container_is_named_from_its_key_and_an_ephemeral_one_anew_each_create(
    fake_docker: FakeDocker,
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    await sandbox.create_session(session_spec(workspace_key="wsN", durability="persistent"))
    first = await sandbox.create_session(session_spec(workspace_key="wsE"))
    await first.destroy()
    await sandbox.create_session(session_spec(workspace_key="wsE"))

    persistent, *ephemeral = fake_docker.store_containers
    assert persistent.name == "tai-sbx.wsN"
    assert [re.fullmatch(r"tai-sbx\.wsE\.[0-9a-f]{8}", c.name or "") is not None for c in ephemeral] == [True, True]
    assert len({c.config["Labels"][MARKER_MAC] for c in fake_docker.store_containers}) == 3


async def test_persistent_session_creates_its_own_container_and_its_key_s_two_marked_volumes(
    fake_docker: FakeDocker,
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsK", durability="persistent"))

    [container] = fake_docker.store_containers
    runtime = await runtime_of(session)
    assert (runtime.id, runtime.home_path) == (container.id, "/home/user")
    assert container.running
    assert set(fake_docker.store_volumes) == {workspace_volume_name("wsK"), home_volume_name("wsK")}
    for volume in fake_docker.store_volumes.values():
        assert volume.labels == {
            MARKER_SANDBOX: "1",
            MARKER_WORKSPACE: "wsK",
            MARKER_DURABILITY: "persistent",
            MARKER_MAKE: ANY,
        }
        assert volume.files == {SESSION_MARKER_NAME: "wsK"}


async def test_the_container_carries_the_markers_of_its_session_and_none_of_the_spec_s_labels(
    fake_docker: FakeDocker,
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsM", labels={"team": "relay"}))

    container = await _container_of(fake_docker, session)
    [endpoint] = container.config["NetworkingConfig"]["EndpointsConfig"].values()
    assert container.config["Labels"] == {
        MARKER_SANDBOX: "1",
        MARKER_WORKSPACE: "wsM",
        MARKER_ROW: session.id,
        MARKER_DURABILITY: "ephemeral",
        MARKER_NETWORK: "egress",
        MARKER_MAC: endpoint["MacAddress"],
    }


async def test_the_container_carries_the_way_host_addresses_it_was_given(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec())
    row = await sandbox.read_session(session.id)

    ref = await sandbox._create_compute(row, session_spec(), ("192.0.2.1", "192.0.2.2"), None, no_claim_to_lose)

    made = fake_docker.store_containers[-1]
    assert ref == {"container": made.id}
    assert made.config["Labels"][MARKER_WAY_HOSTS] == "192.0.2.1,192.0.2.2"


async def test_a_create_whose_compute_fails_keeps_the_disks_it_made(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_docker.seed_image("img:1")

    async def _start_fails(container: FakeContainer) -> None:
        raise DockerError(500, f"start {container.id}: failed")

    monkeypatch.setattr(FakeContainer, "start", _start_fails)
    with pytest.raises(SandboxError, match="docker engine error"):
        await docker_sandbox(fake_docker).create_session(session_spec(workspace_key="wsF", durability="persistent"))

    [container] = fake_docker.store_containers
    assert container.delete_calls == [{"force": True, "v": True}]
    assert set(fake_docker.store_volumes) == {workspace_volume_name("wsF"), home_volume_name("wsF")}
    assert not any(volume.deleted for volume in fake_docker.store_volumes.values())


async def test_persistent_volume_rejected_when_engine_cannot_create(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    fake_docker.volume_create_failures = {workspace_volume_name("wsV")}
    sandbox = docker_sandbox(fake_docker)
    with pytest.raises(SandboxSpecRejectedError, match="persistent"):
        await sandbox.create_session(session_spec(workspace_key="wsV", durability="persistent"))
    assert fake_docker.store_containers == []


async def test_a_home_volume_the_engine_cannot_create_takes_the_workspace_volume_made_before_it_away(
    fake_docker: FakeDocker,
) -> None:
    fake_docker.seed_image("img:1")
    fake_docker.volume_create_failures = {home_volume_name("wsH")}
    sandbox = docker_sandbox(fake_docker)
    with pytest.raises(SandboxSpecRejectedError, match=r"'tai-sbx\.wsH\.home'"):
        await sandbox.create_session(session_spec(workspace_key="wsH", durability="persistent"))
    assert fake_docker.store_volumes[workspace_volume_name("wsH")].deleted


async def test_a_failed_home_volume_leaves_a_workspace_volume_that_stood_before(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    stood = FakeVolume(workspace_volume_name("wsS"))
    fake_docker.store_volumes[stood.name] = stood
    fake_docker.volume_create_failures = {home_volume_name("wsS")}
    with pytest.raises(SandboxSpecRejectedError):
        await docker_sandbox(fake_docker).create_session(session_spec(workspace_key="wsS", durability="persistent"))
    assert not stood.deleted


async def test_a_disk_make_reports_whether_this_call_made_the_volume(fake_docker: FakeDocker) -> None:
    sandbox = docker_sandbox(fake_docker)
    stood = FakeVolume(workspace_volume_name("wsM"), labels={MARKER_WORKSPACE: "wsM"})
    fake_docker.store_volumes[stood.name] = stood
    spec = session_spec(workspace_key="wsM", durability="persistent")

    assert await sandbox._make_disk("wsM", "workspace", spec) is False
    assert await sandbox._make_disk("wsM", "home", spec) is True
    assert await sandbox._make_disk("wsM", "home", spec) is False
    assert stood.labels == {MARKER_WORKSPACE: "wsM"}


async def test_a_cancellation_between_the_two_volumes_takes_the_made_one_away(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_docker.seed_image("img:1")
    create = fake_docker.volumes.create
    at_the_home = asyncio.Event()

    async def _hangs_at_the_home(config: dict[str, Any]) -> FakeVolume:
        if config["Name"] == home_volume_name("wsC"):
            at_the_home.set()
            await asyncio.Event().wait()
        return await create(config)

    monkeypatch.setattr(fake_docker.volumes, "create", _hangs_at_the_home)
    sandbox = docker_sandbox(fake_docker)
    making = asyncio.create_task(
        sandbox._ensure_disks("wsC", session_spec(workspace_key="wsC", durability="persistent"))
    )
    await at_the_home.wait()
    making.cancel()
    with pytest.raises(asyncio.CancelledError):
        await making
    assert fake_docker.store_volumes[workspace_volume_name("wsC")].deleted


@pytest.mark.parametrize("lost", ["cancelled", "unanswered"])
async def test_a_volume_the_engine_made_for_a_create_call_that_did_not_return_is_taken_away(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    fake_docker.seed_image("img:1")
    create = fake_docker.volumes.create
    made = asyncio.Event()

    async def _makes_it_and_does_not_return(config: dict[str, Any]) -> FakeVolume:
        volume = await create(config)
        made.set()
        if lost == "unanswered":
            raise aiohttp.ServerDisconnectedError
        await asyncio.Event().wait()
        return volume

    monkeypatch.setattr(fake_docker.volumes, "create", _makes_it_and_does_not_return)
    making = asyncio.create_task(
        docker_sandbox(fake_docker)._ensure_disks("wsL", session_spec(workspace_key="wsL", durability="persistent"))
    )
    await made.wait()
    if lost == "cancelled":
        making.cancel()
    with pytest.raises(asyncio.CancelledError if lost == "cancelled" else SandboxError):
        await making
    assert [(volume.name, volume.deleted) for volume in fake_docker.store_volumes.values()] == [
        (workspace_volume_name("wsL"), True)
    ]


@pytest.mark.parametrize(
    ("settings", "fields", "error"),
    [
        ({"pull_policy": "never"}, {"image": "absent:1"}, "airgapped"),
        ({}, {"cpu": 0}, "cpu cap"),
        ({}, {"home_path": "/workspace"}, "home_path"),
    ],
    ids=["no-image", "an-unenforceable-cap", "a-home-at-the-workspace"],
)
async def test_a_persistent_create_the_engine_would_fail_makes_no_disk(
    fake_docker: FakeDocker, settings: dict[str, Any], fields: dict[str, Any], error: str
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker, **settings)
    with pytest.raises(SandboxError, match=error):
        await sandbox.create_session(session_spec(workspace_key="wsN", durability="persistent", **fields))
    assert fake_docker.store_volumes == {}


_BOTH_CAPS_REFUSED = "the Docker engine cannot enforce cpu 1.5 (CPUCfsQuota false), memory_mb 512 (MemoryLimit false)"


async def test_the_engine_is_asked_for_the_caps_it_holds_only_where_one_is_named(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    fake_docker.info_error = 500
    sandbox = docker_sandbox(fake_docker)
    await sandbox.refuse_unheld_caps(cpu=None, memory_mb=None)
    await sandbox.create_session(session_spec())
    assert fake_docker.info_reads == 0


async def test_caps_the_engine_cannot_hold_are_refused_with_nothing_made(fake_docker: FakeDocker) -> None:
    fake_docker.info_answer = CAPLESS_ENGINE_INFO
    with pytest.raises(SandboxSpecRejectedError, match=f"^{re.escape(_BOTH_CAPS_REFUSED)}$"):
        await docker_sandbox(fake_docker).refuse_unheld_caps(cpu=1.5, memory_mb=512)
    assert fake_docker.info_reads == 1


@pytest.mark.parametrize(
    ("answer", "error"),
    [({"info_error": 500}, "engine info failed"), ({"info_answer": {"MemoryLimit": True}}, "CPUCfsQuota")],
    ids=["an-engine-that-fails", "an-engine-that-does-not-say"],
)
async def test_an_engine_that_does_not_answer_for_its_caps_fails_the_question(
    fake_docker: FakeDocker, answer: dict[str, Any], error: str
) -> None:
    for name, value in answer.items():
        setattr(fake_docker, name, value)
    with pytest.raises(SandboxError, match=error) as failed:
        await docker_sandbox(fake_docker).refuse_unheld_caps(cpu=1.5, memory_mb=None)
    assert not isinstance(failed.value, SandboxSpecRejectedError)


async def test_a_create_under_caps_the_engine_holds_asks_it_once(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    await docker_sandbox(fake_docker).create_session(session_spec(cpu=1.5, memory_mb=512))
    [container] = fake_docker.store_containers
    assert container.running
    assert fake_docker.info_reads == 1


async def test_a_create_under_caps_the_engine_cannot_hold_makes_nothing(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    fake_docker.info_answer = CAPLESS_ENGINE_INFO
    with pytest.raises(SandboxSpecRejectedError, match=f"^{re.escape(_BOTH_CAPS_REFUSED)}$"):
        await docker_sandbox(fake_docker).create_session(session_spec(cpu=1.5, memory_mb=512))
    assert fake_docker.store_containers == []


async def test_a_default_cap_the_engine_cannot_hold_is_refused_before_the_disks(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    fake_docker.info_answer = CAPLESS_ENGINE_INFO
    sandbox = docker_sandbox(fake_docker, default_memory_mb=256)
    refusal = re.escape("memory_mb 256 (MemoryLimit false)")
    with pytest.raises(SandboxSpecRejectedError, match=refusal):
        await sandbox.create_session(session_spec(workspace_key="wsN", durability="persistent"))
    assert fake_docker.store_containers == []
    assert fake_docker.store_volumes == {}


async def test_the_question_judges_the_caps_given_and_the_create_the_default_too(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    fake_docker.info_answer = {**HOLDING_ENGINE_INFO, "MemoryLimit": False}
    sandbox = docker_sandbox(fake_docker, default_memory_mb=256)
    await sandbox.refuse_unheld_caps(cpu=1.5, memory_mb=None)
    with pytest.raises(SandboxSpecRejectedError, match=r"cannot enforce memory_mb 256 \(MemoryLimit false\)$"):
        await sandbox.create_session(session_spec(cpu=1.5))
    assert fake_docker.store_containers == []


async def test_a_wake_under_caps_the_engine_no_longer_holds_is_refused_and_its_row_stays_asleep(
    fake_docker: FakeDocker,
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    spec = session_spec(workspace_key="wsW", durability="persistent", cpu=1.5, memory_mb=512)
    session = await sandbox.create_session(spec)
    await sandbox.sleep_session(session.id)
    fake_docker.info_answer = CAPLESS_ENGINE_INFO
    with pytest.raises(SandboxSpecRejectedError, match=f"^{re.escape(_BOTH_CAPS_REFUSED)}$"):
        await sandbox.create_session(spec)
    assert (await sandbox.read_session(session.id)).state == "asleep"


async def test_a_vm_isolation_floor_is_refused_before_anything_is_made(fake_docker: FakeDocker) -> None:
    sandbox = docker_sandbox(fake_docker)
    with pytest.raises(SandboxSpecRejectedError, match="vm"):
        await sandbox.create_session(session_spec(isolation="vm"))
    assert fake_docker.store_containers == []


async def test_a_disk_class_is_refused_before_anything_is_made(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    refusal = "this provider runs one disk class; a disk class is not a facet it can honour"
    with pytest.raises(SandboxSpecRejectedError, match=f"^{re.escape(refusal)}$"):
        await sandbox.create_session(session_spec(workspace_key="wsD", durability="persistent", disk_class="fast"))
    assert fake_docker.store_containers == []
    assert fake_docker.store_volumes == {}


async def test_the_capabilities_are_what_a_create_is_honoured_for(fake_docker: FakeDocker) -> None:
    assert await docker_sandbox(fake_docker).capabilities() == ProviderCapabilities(
        tiers=frozenset({"none", "internal", "egress"}),
        egress_allow_list=True,
        internal_cidrs=True,
        isolation=frozenset({"none", "container"}),
        caps=True,
        create_env=True,
        environment=SandboxEnvironmentCapability(form="image", apt=True, custom_image=True),
    )


async def test_a_worker_that_did_not_create_the_session_runs_its_execs(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    spec = session_spec(workspace_key="wsP", env={"TOKEN": SecretStr("s3cr3t")})
    session = await docker_sandbox(fake_docker).create_session(spec)

    reached = await docker_sandbox(fake_docker).get_session(session.id)

    assert (await reached.exec(["true"], timeout_seconds=5)).exit_code == 0
    runtime = await runtime_of(reached)
    assert (runtime.id, runtime.home_path) == (fake_docker.store_containers[0].id, "/home/user")


async def test_the_disks_of_a_key_are_removed_unforced_and_once(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    await sandbox._ensure_disks("wsR", session_spec(workspace_key="wsR", durability="persistent"))
    volumes = list(fake_docker.store_volumes.values())

    await sandbox._remove_disks("wsR")
    await sandbox._remove_disks("wsR")

    assert [(volume.deleted, volume.delete_forced) for volume in volumes] == [(True, False), (True, False)]


async def test_a_disk_in_use_raises_and_the_other_disk_is_still_removed(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    await sandbox._ensure_disks("wsI", session_spec(workspace_key="wsI", durability="persistent"))
    workspace = fake_docker.store_volumes[workspace_volume_name("wsI")]
    workspace.in_use = True

    with pytest.raises(SandboxError, match="in use"):
        await sandbox._remove_disks("wsI")

    assert not workspace.deleted
    assert fake_docker.store_volumes[home_volume_name("wsI")].deleted


async def test_two_disks_in_use_raise_the_first_with_the_second_noted(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    await sandbox._ensure_disks("wsJ", session_spec(workspace_key="wsJ", durability="persistent"))
    for volume in fake_docker.store_volumes.values():
        volume.in_use = True

    with pytest.raises(SandboxError, match="in use") as raised:
        await sandbox._remove_disks("wsJ")

    assert len(raised.value.__notes__) == 1
    assert raised.value.__notes__[0].startswith("also failed: SandboxError(")


async def test_a_create_over_kept_disks_comes_up_over_both(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    spec = session_spec(workspace_key="wsO", durability="persistent")
    first = await sandbox.create_session(spec)
    volumes = dict(fake_docker.store_volumes)
    await first.destroy(remove_workspace=False)

    second = await sandbox.create_session(spec)

    assert fake_docker.store_volumes == volumes
    assert (await _container_of(fake_docker, second)).running
    assert fake_docker.store_containers[0].deleted


async def test_reap_keeps_persistent_volume(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsR", durability="persistent"))

    expires_at = (await session.info()).expires_at
    assert expires_at is not None
    with moved_clock(sandbox, expires_at + timedelta(seconds=1)):
        reaped = await sandbox.reap()

    assert session.id in reaped
    container = fake_docker.store_containers[0]
    assert container.deleted
    # The durable volumes survive the reap.
    assert not any(volume.deleted for volume in fake_docker.store_volumes.values())


async def test_destroy_removes_persistent_volume_unforced(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsD", durability="persistent"))

    await sandbox.destroy_session(session.id)

    for name in (workspace_volume_name("wsD"), home_volume_name("wsD")):
        volume = fake_docker.store_volumes[name]
        assert volume.deleted
        assert volume.delete_forced is False  # never forced


async def test_destroy_surfaces_volume_in_use(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsU", durability="persistent"))
    fake_docker.store_volumes[workspace_volume_name("wsU")].in_use = True

    with pytest.raises(SandboxError, match="in use"):
        await sandbox.destroy_session(session.id)
    # The referencing worker's volume is left in place, never force-removed.
    assert not fake_docker.store_volumes[workspace_volume_name("wsU")].deleted


async def test_destroy_is_idempotent_on_missing_container(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsG"))
    fake_docker.store_containers[0].delete_error = 404  # externally removed

    # A NotFound on the container is swallowed to a no-op on the explicit teardown.
    await sandbox.destroy_session(session.id)


async def test_the_keep_disks_destroy_of_a_gone_container_is_a_no_op(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec())
    fake_docker.store_containers[0].delete_error = 404

    await session.destroy(remove_workspace=False)

    assert await sandbox.session_ledger.read_row(session.id) is None


async def test_recover_orphans_destroys_each_rowless_container_keeping_the_persistent_volume(
    fake_docker: FakeDocker,
) -> None:
    ephemeral = FakeContainer(
        container_id="orphan-eph",
        name="tai-sbx-old-eph",
        config={
            "Labels": {
                MARKER_SANDBOX: "1",
                MARKER_NETWORK: "egress",
                MARKER_DURABILITY: "ephemeral",
                MARKER_WORKSPACE: "old-eph",
            }
        },
    )
    persistent = FakeContainer(
        container_id="orphan-per",
        name="tai-sbx-old-per",
        config={
            "Labels": {
                MARKER_SANDBOX: "1",
                MARKER_NETWORK: "egress",
                MARKER_DURABILITY: "persistent",
                MARKER_WORKSPACE: "old-per",
            }
        },
    )
    fake_docker.store_containers.extend([ephemeral, persistent])
    fake_docker.store_volumes[workspace_volume_name("old-per")] = FakeVolume(workspace_volume_name("old-per"))

    sandbox = docker_sandbox(fake_docker)
    handled = await sandbox.recover_orphans()

    assert ephemeral.deleted
    assert persistent.deleted
    assert not fake_docker.store_volumes[workspace_volume_name("old-per")].deleted
    assert len(handled) == 2


async def test_a_slept_session_wakes_over_its_disks(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    spec = session_spec(workspace_key="wsW", durability="persistent")
    session = await sandbox.create_session(spec)
    slept = await _container_of(fake_docker, session)
    volumes = dict(fake_docker.store_volumes)

    await sandbox.sleep_session(session.id)
    assert slept.deleted
    woken = await sandbox.create_session(spec)

    assert woken.id == session.id
    assert (await _container_of(fake_docker, woken)).running
    assert fake_docker.store_volumes == volumes


async def test_the_kept_workspace_of_a_key_is_removed(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsQ", durability="persistent"))
    await session.destroy(remove_workspace=False)
    assert not any(volume.deleted for volume in fake_docker.store_volumes.values())

    await sandbox.remove_workspace("wsQ")

    assert all(volume.deleted for volume in fake_docker.store_volumes.values())


async def test_a_worker_that_did_not_create_the_session_destroys_it_with_its_disks(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsPd", durability="persistent"))
    container = await _container_of(fake_docker, session)

    await docker_sandbox(fake_docker).destroy_session(session.id)

    assert container.deleted
    assert all(volume.deleted for volume in fake_docker.store_volumes.values())
    assert await sandbox.session_ledger.read_row(session.id) is None


# -- a leftover under a persistent key's name -----------------------------------------


async def _slept_row(sandbox: DockerSandbox, spec: SandboxSessionSpec) -> SessionRow:
    """The row of a persistent session of ``spec``, slept: its disks stand and no container of it."""
    session = await sandbox.create_session(spec)
    await sandbox.sleep_session(session.id)
    return await sandbox.read_session(session.id)


def _leftover(fake_docker: FakeDocker, key: str) -> FakeContainer:
    """A container a creator that stopped left standing under ``key``'s persistent name."""
    labels = {
        MARKER_SANDBOX: "1",
        MARKER_NETWORK: "egress",
        MARKER_WORKSPACE: key,
        MARKER_DURABILITY: "persistent",
        MARKER_ROW: "gone",
    }
    leftover = FakeContainer(container_id="leftover", name=f"tai-sbx.{key}", config={"Labels": labels})
    leftover.running = True
    fake_docker.store_containers.append(leftover)
    return leftover


async def test_a_leftover_under_the_key_s_name_is_removed_by_its_id_after_the_renewal_and_the_create_goes_on(
    fake_docker: FakeDocker, caplog: pytest.LogCaptureFixture
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    spec = session_spec(workspace_key="wsL", durability="persistent")
    row = await _slept_row(sandbox, spec)
    leftover = _leftover(fake_docker, "wsL")
    renewals: list[bool] = []

    async def _renew() -> None:
        renewals.append(leftover.deleted)

    with caplog.at_level(logging.WARNING, logger="tai42_sandbox_docker.provider"):
        ref = await sandbox._create_compute(row, spec, (), None, _renew)

    assert renewals == [False]
    assert leftover.delete_calls == [{"force": True, "v": True}]
    [made] = [c for c in fake_docker.store_containers if c.id == ref["container"]]
    assert (made.name, made.running) == ("tai-sbx.wsL", True)
    assert caplog.messages == [
        "removed the container leftover left standing under the name tai-sbx.wsL, then created the session's anew"
    ]


async def test_a_leftover_gone_before_its_read_is_removed_by_no_one_and_the_create_goes_on(
    fake_docker: FakeDocker, caplog: pytest.LogCaptureFixture
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    spec = session_spec(workspace_key="wsN", durability="persistent")
    row = await _slept_row(sandbox, spec)
    leftover = _leftover(fake_docker, "wsN")

    async def _renew_while_another_end_removes_it() -> None:
        leftover.deleted = True

    with caplog.at_level(logging.WARNING, logger="tai42_sandbox_docker.provider"):
        ref = await sandbox._create_compute(row, spec, (), None, _renew_while_another_end_removes_it)

    assert leftover.delete_calls == []
    [made] = [c for c in fake_docker.store_containers if c.id == ref["container"]]
    assert (made.name, made.running) == ("tai-sbx.wsN", True)
    assert caplog.messages == []


async def test_a_leftover_s_accepts_are_removed_inside_the_create_s_one_hold(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    spec = session_spec(workspace_key="wsA", durability="persistent")
    row = await _slept_row(sandbox, spec)
    leftover = _leftover(fake_docker, "wsA")
    leftover.config["Labels"] |= {MARKER_WAY_HOSTS: "192.0.2.1", MARKER_MAC: "02:00:00:00:00:01"}

    await asyncio.wait_for(sandbox._create_compute(row, spec, (), None, no_claim_to_lose), timeout=5)

    assert leftover.deleted
    assert fake_docker.helper_scripts[-1] == own_accepts_removal_script("02:00:00:00:00:01", ["192.0.2.1"])


async def test_a_creator_whose_claim_is_lost_at_the_renewal_removes_no_leftover(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    spec = session_spec(workspace_key="wsX", durability="persistent")
    row = await _slept_row(sandbox, spec)
    leftover = _leftover(fake_docker, "wsX")

    async def _lost() -> None:
        raise ClaimLostError("the claim of wsX was lost at its renewal")

    with pytest.raises(ClaimLostError):
        await sandbox._create_compute(row, spec, (), None, _lost)
    assert not leftover.deleted
    assert [c.id for c in fake_docker.store_containers if not c.deleted] == ["leftover"]


async def test_a_name_still_taken_after_the_leftover_s_removal_fails_the_create(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    spec = session_spec(workspace_key="wsT", durability="persistent")
    row = await _slept_row(sandbox, spec)
    leftover = _leftover(fake_docker, "wsT")
    leftover.removing = True

    with pytest.raises(SandboxError, match=r"docker engine error \[409\]: Conflict"):
        await sandbox._create_compute(row, spec, (), None, no_claim_to_lose)
    assert [c.id for c in fake_docker.store_containers if not c.deleted] == ["leftover"]


# -- a disk gone before the compute ------------------------------------------------


@pytest.mark.parametrize("disk", ["workspace", "home"])
async def test_a_compute_over_a_disk_that_does_not_stand_raises_the_disk_gone_and_makes_nothing(
    fake_docker: FakeDocker, disk: str
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    spec = session_spec(workspace_key="wsG", durability="persistent")
    session = await sandbox.create_session(spec)
    row = await sandbox.read_session(session.id)
    await sandbox.sleep_session(session.id)
    gone = workspace_volume_name("wsG") if disk == "workspace" else home_volume_name("wsG")
    del fake_docker.store_volumes[gone]
    made = len(fake_docker.store_containers)

    with pytest.raises(SandboxDiskGoneError) as raised:
        await sandbox._create_compute(row, spec, (), None, no_claim_to_lose)

    assert raised.value.disk == disk
    assert len(fake_docker.store_containers) == made
    assert gone not in fake_docker.store_volumes


# -- what the compute reports ------------------------------------------------------


async def test_a_session_reports_the_caps_its_container_runs_with(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(cpu=1.5, memory_mb=512))

    info = await sandbox.session_info(session.id)

    assert (info.cpu, info.memory) == (SandboxResourceReading(value=1.5), SandboxResourceReading(value=512))


async def test_a_session_with_no_cap_reports_why_it_reports_no_value(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec())

    info = await sandbox.session_info(session.id)

    assert (info.cpu, info.memory) == (
        SandboxResourceReading(reason="the container runs with no cpu cap"),
        SandboxResourceReading(reason="the container runs with no memory cap"),
    )
